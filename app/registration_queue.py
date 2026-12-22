"""Cadastro facial em segundo plano.

O botão Cadastrar só salva a foto e põe o cadastro aqui. Duas threads mandam
ao facial com a mesma lógica de antes (DeviceFleet.register_member) e, só
quando o facial confirma, o sócio entra em members. A fila é só deste PC:
não vai para a sincronização nem para a nuvem.

O OK exame (renovação) usa a mesma fila: o exame só é renovado no banco
depois que o facial confirma (DeviceFleet.renew_member), contando da hora do
clique.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Optional

from app import db
from app.config import exam_expires_from
from app.intelbras_client import (
    DeviceError,
    FaceIDConflict,
    face_photo,
    fleet_for_pool,
    registration_fits_panel,
)

logger = logging.getLogger(__name__)

WORKER_COUNT = 2
BUSY_RETRY_SECONDS = 5.0
IDLE_WAIT_SECONDS = 2.0

_stop_event = threading.Event()
_wake_event = threading.Event()
_start_lock = threading.Lock()
_threads: list[threading.Thread] = []
_resumed = False

# Um cadastro por vez em cada facial: lock por base_url.
_device_locks: dict[str, threading.Lock] = {}
_device_locks_guard = threading.Lock()
# Só uma thread escolhe o próximo job de cada vez.
_claim_lock = threading.Lock()
# Gerar a matrícula e gravar o job sem outro cadastro no meio.
_enqueue_lock = threading.Lock()


class RetakeError(Exception):
    """O cadastro a refazer não existe mais ou não está com erro."""


# --- Fila --------------------------------------------------------------------


def _free_registration() -> str:
    """AP + 8 dígitos do relógio, somando 1 até achar uma que ninguém usa."""
    number = int(time.time()) % 100000000
    for _ in range(100000000):
        candidate = f"AP{number:08d}"
        if registration_fits_panel(candidate) and not db.registration_taken(candidate):
            return candidate
        number = (number + 1) % 100000000
    raise RuntimeError("Nenhuma matrícula livre.")


def _remove_photo(photo_path: Optional[str]) -> None:
    if not photo_path:
        return
    try:
        Path(photo_path).unlink(missing_ok=True)
    except OSError:
        logger.warning("Não foi possível apagar a foto %s", photo_path)


def enqueue(
    name: str,
    pool: Optional[str],
    photo_path: Path | str,
    registration: Optional[str] = None,
    *,
    retake_of: Optional[int] = None,
) -> tuple[db.RegistrationJob, Optional[str]]:
    """Põe o cadastro na fila e acorda o worker. Devolve o job e um aviso (nome repetido).

    retake_of: job com erro que esta foto substitui. Ele e a foto dele somem e a
    matrícula dele é reaproveitada.
    """
    name = name.strip()
    with _enqueue_lock:
        if retake_of is not None:
            old = db.get_job(retake_of)
            if old is None or old.state != "failed":
                raise RetakeError("Esse cadastro não está mais esperando outra foto.")
            registration = old.registration
            # registration é UNIQUE: o antigo sai antes do novo entrar.
            db.delete_job(old.id)
            if Path(old.photo_path) != Path(photo_path):
                _remove_photo(old.photo_path)
        used = db.name_in_use(name)
        reg = registration or _free_registration()
        job = db.create_job(name=name, registration=reg, pool=pool, photo_path=str(photo_path))
    warning = None
    if used == "cadastrado":
        warning = f"Já existe um sócio com o nome {name}. Confira se não é a mesma pessoa."
    elif used == "fila":
        warning = f"{name} já está na fila de cadastro. Confira se não é a mesma pessoa."
    start_registration_worker()
    _wake_event.set()
    return job, warning


class AlreadyQueued(Exception):
    """Esse sócio já tem uma renovação na fila ou sendo enviada."""


def enqueue_renewal(member: db.Member, photo_path: Optional[Path | str]) -> db.RegistrationJob:
    """Põe o OK exame de um sócio na fila. A foto é a salva dele: nunca é apagada pela fila."""
    with _enqueue_lock:
        old = db.job_for_registration(member.registration)
        if old is not None:
            if old.state in {"queued", "sending"}:
                raise AlreadyQueued(f"O OK exame de {member.name} já está na fila do Intelbras.")
            # registration é UNIQUE: o job antigo (cadastro feito ou renovação anterior) sai.
            db.delete_job(old.id)
        job = db.create_job(
            name=member.name,
            registration=member.registration,
            pool=member.pool,
            photo_path=str(photo_path) if photo_path else "",
            kind="renew",
            member_id=member.id,
        )
    start_registration_worker()
    _wake_event.set()
    return job


def retry(job_id: int) -> db.RegistrationJob:
    """Renovação com erro volta para a fila com a foto que o sócio tem agora."""
    with _enqueue_lock:
        job = db.get_job(job_id)
        if job is None or job.state != "failed" or not job.is_renewal:
            raise RetakeError("Essa renovação não está mais esperando.")
        member = db.get_member(job.member_id) if job.member_id else None
        if member is None:
            db.delete_job(job.id)
            raise RetakeError(f"{job.name} não está mais cadastrado.")
        db.delete_job(job.id)
        photo = ""
        if member.photo_path and Path(member.photo_path).is_file():
            try:
                photo = str(face_photo(Path(member.photo_path)))
            except DeviceError:
                photo = member.photo_path
        new_job = db.create_job(
            name=member.name,
            registration=member.registration,
            pool=member.pool,
            photo_path=photo,
            # O exame continua contando do primeiro clique.
            requested_at=job.requested_at,
            kind="renew",
            member_id=member.id,
        )
    start_registration_worker()
    _wake_event.set()
    return new_job


def discard(job_id: int) -> db.RegistrationJob:
    """Apaga um job com erro e a foto dele. O facial já foi limpo pelo rollback.

    Renovação: só some o aviso; a foto é a do sócio e fica.
    """
    job = db.get_job(job_id)
    if job is None or job.state != "failed":
        raise RetakeError("Só dá para descartar um cadastro que deu erro.")
    db.delete_job(job.id)
    if not job.is_renewal:
        _remove_photo(job.photo_path)
    return job


def pending_count() -> int:
    """Cadastros na fila ou sendo enviados."""
    return db.pending_job_count()


# --- Locks dos faciais ---------------------------------------------------------


def _lock_for(url: str) -> threading.Lock:
    with _device_locks_guard:
        lock = _device_locks.get(url)
        if lock is None:
            lock = _device_locks[url] = threading.Lock()
        return lock


def _job_urls(fleet) -> list[str]:
    # Ordem fixa: dois jobs nunca esperam um pelo lock do outro.
    return sorted({client.base_url for client in fleet.clients})


def _try_acquire(urls: list[str]) -> Optional[list[threading.Lock]]:
    taken: list[threading.Lock] = []
    for url in urls:
        lock = _lock_for(url)
        if not lock.acquire(blocking=False):
            for held in reversed(taken):
                held.release()
            return None
        taken.append(lock)
    return taken


def _acquire(urls: list[str]) -> list[threading.Lock]:
    taken = []
    for url in urls:
        lock = _lock_for(url)
        lock.acquire()
        taken.append(lock)
    return taken


def _release(locks: list[threading.Lock]) -> None:
    for lock in reversed(locks):
        lock.release()


# --- Worker --------------------------------------------------------------------


def _claim():
    """Primeiro job da fila cujos faciais estão livres, já marcado como sending."""
    with _claim_lock:
        for job in db.list_jobs_in_state("queued"):
            fleet = fleet_for_pool(job.pool)
            locks = _try_acquire(_job_urls(fleet))
            if locks is None:
                continue
            if db.claim_job(job.id):
                return job, fleet, locks
            _release(locks)
    return None


def _run_renewal(job: db.RegistrationJob, fleet) -> None:
    member = db.get_member(job.member_id) if job.member_id else None
    if member is None:
        db.set_job_state(job.id, "failed", error="O sócio foi excluído antes do envio.")
        return
    photo = Path(job.photo_path) if job.photo_path else None
    try:
        created = fleet.renew_member(
            name=member.name,
            registration=member.registration,
            image_path=photo,
            previous_device_user_id=member.device_user_id,
        )
    except (DeviceError, FaceIDConflict) as exc:
        logger.error("Renovação de %s (%s) não concluída: %s", member.name, member.registration, exc)
        db.set_job_state(job.id, "failed", error=str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception("Erro inesperado na renovação de %s", member.name)
        db.set_job_state(job.id, "failed", error=f"Erro inesperado: {exc}")
        return

    # O exame conta da hora do clique, não da confirmação.
    updated = db.renew_member(member.id, expires_at=exam_expires_from(job.requested_at))
    if updated is None:
        # Excluído enquanto o facial recebia: ele não pode ficar no aparelho.
        try:
            fleet.delete_user(registration=member.registration)
        except DeviceError as cleanup:
            logger.warning("Não foi possível tirar %s do facial: %s", member.registration, cleanup)
        db.set_job_state(job.id, "failed", error="O sócio foi excluído durante o envio.")
        return
    if created.device_user_id != member.device_user_id:
        db.update_device_user_id(member.id, created.device_user_id)
    db.set_job_state(job.id, "done", member_id=member.id)
    from app.expiry import reschedule
    from app.sync import request_sync

    request_sync()
    reschedule()


def _run(job: db.RegistrationJob, fleet) -> None:
    if job.is_renewal:
        _run_renewal(job, fleet)
        return
    try:
        created = fleet.register_member(job.name, Path(job.photo_path), registration=job.registration)
    except (DeviceError, FaceIDConflict) as exc:
        # O rollback no facial já aconteceu dentro do fleet. A foto fica para refazer.
        logger.error("Cadastro de %s (%s) não concluído: %s", job.name, job.registration, exc)
        db.set_job_state(job.id, "failed", error=str(exc))
        return
    except Exception as exc:  # noqa: BLE001 — o job vira erro, a thread continua
        logger.exception("Erro inesperado no cadastro de %s", job.name)
        db.set_job_state(job.id, "failed", error=f"Erro inesperado: {exc}")
        return

    try:
        member = db.create_member(
            name=job.name,
            registration=created.registration,
            device_user_id=created.device_user_id,
            photo_path=job.photo_path,
            # O exame conta da hora do clique, não da confirmação.
            expires_at=exam_expires_from(job.requested_at),
            pool=job.pool,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("Sócio %s entrou no facial mas não foi gravado", job.name)
        try:
            fleet.delete_user(registration=job.registration)
        except DeviceError as cleanup:
            logger.warning("Não foi possível tirar %s do facial: %s", job.registration, cleanup)
        db.set_job_state(job.id, "failed", error=f"Erro inesperado: {exc}")
        return

    db.set_job_state(job.id, "done", member_id=member.id)
    from app.sync import request_sync

    request_sync()


def _process_one() -> bool:
    """Roda um job. False quando não havia nada para fazer agora."""
    from app import updater

    claimed = _claim()
    if claimed is None:
        return False
    job, fleet, locks = claimed
    busy = False
    try:
        with updater.busy_operation():
            _run(job, fleet)
    except updater.Busy:
        # Instalação em curso: o job volta para a fila e tenta depois, sem virar erro.
        db.set_job_state(job.id, "queued")
        busy = True
    finally:
        _release(locks)
        _wake_event.set()  # o facial ficou livre: outro job pode estar esperando por ele
    if busy:
        _stop_event.wait(BUSY_RETRY_SECONDS)
    return True


def _resume_interrupted(jobs: list[db.RegistrationJob]) -> None:
    """Programa fechou no meio: apaga o que pode ter ficado no facial e põe de volta na fila."""
    for job in jobs:
        if job.is_renewal:
            # Renovar de novo é seguro: quem já está com o rosto no facial fica como está.
            db.set_job_state(job.id, "queued")
            continue
        fleet = fleet_for_pool(job.pool)
        locks = _acquire(_job_urls(fleet))
        try:
            for client in fleet.clients:
                try:
                    client.delete_user(registration=job.registration)
                except DeviceError as exc:
                    logger.info("Retomada: %s não saiu de %s: %s", job.registration, client.base_url, exc)
                except Exception:  # noqa: BLE001 — retomar não pode travar a fila
                    logger.exception("Retomada: falha ao limpar %s em %s", job.registration, client.base_url)
            db.set_job_state(job.id, "queued")
        finally:
            _release(locks)
    _wake_event.set()


def _worker_loop() -> None:
    while not _stop_event.is_set():
        try:
            worked = _process_one()
        except Exception:  # noqa: BLE001
            logger.exception("Falha na fila de cadastro")
            worked = False
        if worked:
            continue
        _wake_event.wait(IDLE_WAIT_SECONDS)
        _wake_event.clear()


def _supervisor(interrupted: list[db.RegistrationJob]) -> None:
    try:
        _resume_interrupted(interrupted)
    except Exception:  # noqa: BLE001
        logger.exception("Falha ao retomar cadastros interrompidos")
    _worker_loop()


def start_registration_worker() -> None:
    global _resumed
    with _start_lock:
        if _threads and all(thread.is_alive() for thread in _threads):
            return
        alive = [thread for thread in _threads if thread.is_alive()]
        _stop_event.clear()
        if not _resumed:
            # Primeira partida do processo: os que ficaram em sending são lidos antes de
            # qualquer worker pegar um job novo, e a primeira thread os retoma.
            _resumed = True
            interrupted = db.list_jobs_in_state("sending")
            first = threading.Thread(
                target=_supervisor, args=(interrupted,), name="registration-worker-1", daemon=True
            )
            alive.append(first)
            first.start()
        while len(alive) < WORKER_COUNT:
            thread = threading.Thread(
                target=_worker_loop,
                name=f"registration-worker-{len(alive) + 1}",
                daemon=True,
            )
            alive.append(thread)
            thread.start()
        _threads[:] = alive


def stop_registration_worker(timeout: float = 5.0) -> None:
    _stop_event.set()
    _wake_event.set()
    with _start_lock:
        threads = list(_threads)
        _threads.clear()
    for thread in threads:
        thread.join(timeout)
