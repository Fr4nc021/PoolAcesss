"""Testa o cadastro facial em segundo plano contra faciais de mentira.

O botão Cadastrar só põe o cadastro na fila; duas threads mandam ao facial
com a mesma conferência de antes e o sócio só entra em members depois que o
facial confirma.
"""

from __future__ import annotations

import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

_real_sleep = time.sleep  # test_face_and_block troca time.sleep por uma função vazia

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_face_and_block import FakeClient, _photo  # noqa: E402 — monta o ambiente de teste
from test_face_id_conflict import PhotoDevice  # noqa: E402

import app.config as config  # noqa: E402
import app.db as db  # noqa: E402
import app.intelbras_client as ic  # noqa: E402
import app.registration_queue as rq  # noqa: E402
import app.sync as sync  # noqa: E402
import app.updater as updater  # noqa: E402
from app.update_core import UpdateError  # noqa: E402

sync.request_sync = lambda: None  # noqa: E731 — sem outro PC nem nuvem no teste


class SlowClient(FakeClient):
    """Facial de mentira que demora um pouco no cadastro e anota quem estava dentro ao mesmo tempo."""

    active: dict[str, int] = {}
    peak: dict[str, int] = {}
    overlaps: list[tuple[str, ...]] = []
    guard = threading.Lock()
    delay = 0.0

    def register_member(self, name, image_path, **kwargs):
        cls = SlowClient
        with cls.guard:
            cls.active[self.base_url] = cls.active.get(self.base_url, 0) + 1
            cls.peak[self.base_url] = max(cls.peak.get(self.base_url, 0), cls.active[self.base_url])
            busy = tuple(sorted(url for url, count in cls.active.items() if count))
            if len(busy) > 1:
                cls.overlaps.append(busy)
        try:
            _real_sleep(cls.delay)
            return super().register_member(name, image_path, **kwargs)
        finally:
            with cls.guard:
                cls.active[self.base_url] -= 1


def _env(tmp: Path, name: str, *, slow: bool = False) -> dict[str, PhotoDevice]:
    """Banco novo e um facial por piscina: normal em facial-n, térmica em facial-t."""
    rq.stop_registration_worker()
    config.DB_PATH = tmp / f"{name}.db"
    db.DB_PATH = config.DB_PATH
    db.init_db()
    devices = {"normal": PhotoDevice("http://facial-n"), "termica": PhotoDevice("http://facial-t")}
    devices["termica"].next_face = 5000  # FaceIDs diferentes entre os dois aparelhos
    client_cls = SlowClient if slow else FakeClient

    def fleet_for_pool(pool):
        wanted = [part for part in (pool or "normal,termica").split(",") if part]
        return ic.DeviceFleet([client_cls(devices[part]) for part in wanted])

    rq.fleet_for_pool = fleet_for_pool
    return devices


def _picture(tmp: Path, name: str, size=(480, 640)) -> Path:
    return ic.prepare_face_photo(_photo(tmp / f"{name}.jpg", size=size))


def _wait(job_id: int, states=("done", "failed"), timeout: float = 15.0) -> db.RegistrationJob:
    limit = time.monotonic() + timeout
    while time.monotonic() < limit:
        job = db.get_job(job_id)
        if job is not None and job.state in states:
            return job
        _real_sleep(0.02)
    raise AssertionError(f"job {job_id} não chegou em {states}: {db.get_job(job_id)}")


def test_queue_releases(tmp: Path) -> None:
    devices = _env(tmp, "libera")
    photo = _picture(tmp, "ana")
    clicked = datetime.now()
    started = time.monotonic()
    job, warning = rq.enqueue("Ana", "normal", photo)
    assert time.monotonic() - started < 1.0, "enfileirar não espera o facial"
    assert warning is None
    assert job.state == "queued" and db.get_member_by_registration(job.registration) is None

    done = _wait(job.id)
    assert done.state == "done", done.error
    member = db.get_member(done.member_id)
    assert member is not None and member.registration == job.registration
    assert member.pool == "normal"
    assert member.medical_exam_expires_at == config.exam_expires_from(job.requested_at)
    assert abs((job.requested_at - clicked).total_seconds()) < 2, "vencimento conta da hora do clique"
    assert devices["normal"]._by_userid(job.registration) is not None
    assert devices["termica"]._by_userid(job.registration) is None, "só o facial da piscina escolhida"
    assert db.pending_job_count() == 0
    assert [j.id for j in db.list_jobs()] == [job.id], "liberado há pouco ainda aparece na lista"


def test_refused_photo(tmp: Path) -> None:
    devices = _env(tmp, "recusada")
    devices["normal"].faces_ok = False
    photo = _picture(tmp, "bia")
    job, _ = rq.enqueue("Bia", "normal", photo)
    failed = _wait(job.id)
    assert failed.state == "failed"
    assert failed.error and ic.FACE_NOT_ACCEPTED_MSG in failed.error, failed.error
    assert db.get_member_by_registration(job.registration) is None, "nada entra em members"
    assert photo.is_file(), "a foto fica para refazer"
    assert devices["normal"]._by_userid(job.registration) is None, "o facial fica sem o usuário"
    assert db.pending_job_count() == 0


def test_retake_keeps_registration(tmp: Path) -> None:
    devices = _env(tmp, "refazer")
    devices["normal"].faces_ok = False
    first_photo = _picture(tmp, "caio1")
    first, _ = rq.enqueue("Caio", "normal", first_photo)
    assert _wait(first.id).state == "failed"

    devices["normal"].faces_ok = True
    second_photo = _picture(tmp, "caio2", size=(500, 640))
    second, _ = rq.enqueue("Caio", "normal", second_photo, retake_of=first.id)
    assert second.registration == first.registration, "mesma matrícula"
    assert db.get_job(first.id) is None, "o job antigo some"
    assert not first_photo.exists(), "a foto antiga some"
    done = _wait(second.id)
    assert done.state == "done", done.error
    assert db.get_member(done.member_id).registration == first.registration

    try:
        rq.enqueue("Caio", "normal", second_photo, retake_of=first.id)
    except rq.RetakeError:
        pass
    else:
        raise AssertionError("refazer um job que não existe mais precisa recusar")


def test_discard(tmp: Path) -> None:
    devices = _env(tmp, "descartar")
    devices["termica"].faces_ok = False
    photo = _picture(tmp, "duda")
    job, _ = rq.enqueue("Duda", "termica", photo)
    assert _wait(job.id).state == "failed"
    rq.discard(job.id)
    assert db.get_job(job.id) is None
    assert not photo.exists()
    try:
        rq.discard(job.id)
    except rq.RetakeError:
        pass
    else:
        raise AssertionError("descartar duas vezes precisa recusar")


def test_same_second_registrations(tmp: Path) -> None:
    _env(tmp, "mesmo_segundo")
    rq.stop_registration_worker()
    original_start = rq.start_registration_worker
    rq.start_registration_worker = lambda: None  # só a matrícula importa aqui
    original_time = rq.time.time
    rq.time.time = lambda: 1_700_000_000.0
    try:
        db.create_member(
            name="Antigo", registration="AP00000000", device_user_id=1, photo_path=None,
        )  # 1_700_000_000 % 100000000 == 0: a primeira candidata já está em uso
        regs = {rq.enqueue(f"Pessoa {i}", "normal", tmp / f"p{i}.jpg")[0].registration for i in range(5)}
    finally:
        rq.time.time = original_time
        rq.start_registration_worker = original_start
    assert len(regs) == 5, regs
    assert "AP00000000" not in regs
    assert all(ic.registration_fits_panel(reg) for reg in regs), regs


def test_one_job_per_device(tmp: Path) -> None:
    _env(tmp, "um_por_vez", slow=True)
    SlowClient.active.clear()
    SlowClient.peak.clear()
    SlowClient.overlaps.clear()
    SlowClient.delay = 0.3
    try:
        jobs = [
            rq.enqueue("Normal 1", "normal", _picture(tmp, "n1"))[0],
            rq.enqueue("Normal 2", "normal", _picture(tmp, "n2", size=(500, 640)))[0],
            rq.enqueue("Termica 1", "termica", _picture(tmp, "t1", size=(520, 640)))[0],
        ]
        for job in jobs:
            assert _wait(job.id).state == "done", db.get_job(job.id).error
    finally:
        SlowClient.delay = 0.0
    assert SlowClient.peak["http://facial-n"] == 1, "dois cadastros ao mesmo tempo no mesmo facial"
    assert SlowClient.peak["http://facial-t"] == 1
    assert ("http://facial-n", "http://facial-t") in SlowClient.overlaps, "faciais diferentes rodam em paralelo"


def test_resume_interrupted(tmp: Path) -> None:
    devices = _env(tmp, "retomada")
    rq.stop_registration_worker()
    photo = _picture(tmp, "eva")
    job = db.create_job(name="Eva", registration="AP12345678", pool="normal", photo_path=str(photo))
    assert db.claim_job(job.id)
    # O programa fechou com o usuário já no facial, mas sem a conferência.
    devices["normal"].users["77"] = {"ID": "77", "UserID": "AP12345678", "Name": "Eva", "FaceID": "0"}
    deletes = []
    original_handler = devices["normal"].handler

    def handler(request):
        if request.url.path == "/api/user/del":
            deletes.append(request.content)
        return original_handler(request)

    devices["normal"].handler = handler
    rq._resumed = False  # como se o programa abrisse de novo
    rq.start_registration_worker()
    done = _wait(job.id)
    assert deletes, "o usuário que ficou no facial é apagado antes de refazer"
    assert done.state == "done", done.error
    user = devices["normal"]._by_userid("AP12345678")
    assert user is not None and user["ID"] != "77", "recadastrado do zero com a foto salva"


def test_update_waits_for_queue(tmp: Path) -> None:
    _env(tmp, "atualizacao")
    rq.stop_registration_worker()
    job = db.create_job(name="Fabi", registration="AP22222222", pool="normal", photo_path=str(tmp / "f.jpg"))
    try:
        updater.install()
    except UpdateError as exc:
        assert str(exc) == "Há cadastros em andamento. Tente em instantes.", exc
    else:
        raise AssertionError("instalar com fila pendente precisa recusar")
    db.set_job_state(job.id, "failed", error="x")
    assert db.pending_job_count() == 0, "com erro não segura a atualização"


def test_same_name_only_warns(tmp: Path) -> None:
    _env(tmp, "nome_repetido")
    db.create_member(name="Gabi Souza", registration="G1", device_user_id=1, photo_path=None)
    job, warning = rq.enqueue("gabi  SOUZA", "normal", _picture(tmp, "gabi"))
    assert warning and "Já existe" in warning, warning
    assert job.state == "queued"
    _, warning = rq.enqueue("Hugo", "normal", _picture(tmp, "hugo1"))
    assert warning is None
    second, warning = rq.enqueue("HUGO", "normal", _picture(tmp, "hugo2", size=(500, 640)))
    assert warning and "fila" in warning, warning
    assert second.state == "queued", "nome repetido não bloqueia"
    for item in db.list_jobs():
        _wait(item.id)


def _member_on_device(tmp: Path, devices, name: str, registration: str):
    """Sócio cadastrado pela fila."""
    photo = _picture(tmp, name.lower())
    job, _ = rq.enqueue(name, "normal", photo, registration=registration)
    done = _wait(job.id)
    assert done.state == "done", done.error
    return db.get_member(done.member_id), photo


def test_renewal_queued(tmp: Path) -> None:
    devices = _env(tmp, "renova", slow=True)
    member, photo = _member_on_device(tmp, devices, "Iara", "AP30000001")
    db.mark_blocked(member.id)
    devices["normal"].users.pop(next(k for k, u in devices["normal"].users.items() if u["UserID"] == "AP30000001"))
    SlowClient.delay = 0.4
    try:
        clicked = datetime.now()
        started = time.monotonic()
        job = rq.enqueue_renewal(db.get_member(member.id), photo)
        assert time.monotonic() - started < 0.3, "OK exame não espera o facial"
        assert job.is_renewal and job.member_id == member.id
        assert db.get_member(member.id).access_blocked, "só renova depois da confirmação"
        try:
            rq.enqueue_renewal(db.get_member(member.id), photo)
        except rq.AlreadyQueued:
            pass
        else:
            raise AssertionError("segundo OK exame do mesmo sócio não entra na fila")
        done = _wait(job.id)
    finally:
        SlowClient.delay = 0.0
    assert done.state == "done", done.error
    renewed = db.get_member(member.id)
    assert not renewed.access_blocked and not renewed.is_expired
    assert renewed.medical_exam_expires_at == config.exam_expires_from(job.requested_at)
    assert abs((job.requested_at - clicked).total_seconds()) < 2, "vencimento conta da hora do clique"
    assert devices["normal"]._by_userid("AP30000001") is not None, "voltou ao facial com a foto salva"
    assert photo.is_file()


def test_renewal_refused_keeps_photo(tmp: Path) -> None:
    devices = _env(tmp, "renova_recusada")
    member, photo = _member_on_device(tmp, devices, "Joel", "AP30000002")
    db.mark_blocked(member.id)
    devices["normal"].users.pop(next(k for k, u in devices["normal"].users.items() if u["UserID"] == "AP30000002"))
    devices["normal"].faces_ok = False
    job = rq.enqueue_renewal(db.get_member(member.id), photo)
    failed = _wait(job.id)
    assert failed.state == "failed" and failed.is_renewal
    assert db.get_member(member.id).access_blocked, "exame não renovado"
    assert db.pending_job_count() == 0

    devices["normal"].faces_ok = True
    again = rq.retry(job.id)
    assert again.requested_at == job.requested_at, "continua contando do primeiro clique"
    done = _wait(again.id)
    assert done.state == "done", done.error
    assert not db.get_member(member.id).access_blocked

    devices["normal"].faces_ok = False
    db.mark_blocked(member.id)
    devices["normal"].users.pop(next(k for k, u in devices["normal"].users.items() if u["UserID"] == "AP30000002"))
    third = _wait(rq.enqueue_renewal(db.get_member(member.id), photo).id)
    assert third.state == "failed"
    rq.discard(third.id)
    assert photo.is_file(), "descartar a renovação não apaga a foto do sócio"
    assert db.get_member(member.id) is not None


def test_renewal_resume_does_not_delete(tmp: Path) -> None:
    devices = _env(tmp, "renova_retomada")
    member, photo = _member_on_device(tmp, devices, "Lia", "AP30000003")
    rq.stop_registration_worker()
    job = rq.enqueue_renewal(db.get_member(member.id), photo)
    rq.stop_registration_worker()
    if db.get_job(job.id).state == "queued":
        assert db.claim_job(job.id)
    deletes = []
    original_handler = devices["normal"].handler

    def handler(request):
        if request.url.path == "/api/user/del":
            deletes.append(request.content)
        return original_handler(request)

    devices["normal"].handler = handler
    rq._resumed = False
    rq.start_registration_worker()
    done = _wait(job.id)
    assert done.state == "done", done.error
    assert not deletes, "sócio com rosto no facial não é apagado na retomada"


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        try:
            test_queue_releases(root)
            test_refused_photo(root)
            test_retake_keeps_registration(root)
            test_discard(root)
            test_same_second_registrations(root)
            test_one_job_per_device(root)
            test_resume_interrupted(root)
            test_update_waits_for_queue(root)
            test_same_name_only_warns(root)
            test_renewal_queued(root)
            test_renewal_refused_keeps_photo(root)
            test_renewal_resume_does_not_delete(root)
        finally:
            rq.stop_registration_worker()
    print("background registration ok")


if __name__ == "__main__":
    main()
