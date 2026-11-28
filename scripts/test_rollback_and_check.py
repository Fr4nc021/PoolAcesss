"""Testa o botão "Voltar para a versão anterior" e o "Testar cadastro" do ADM."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_face_and_block import FakeClient  # noqa: E402 — monta o ambiente de teste
from test_face_id_conflict import PhotoDevice  # noqa: E402
from test_fast_registration import _picture  # noqa: E402
from test_updater import _install_layout, _plan  # noqa: E402

import app.intelbras_client as ic
import app.registration_check as registration_check
from app import updater, updater_main


def _fake_updater_runs() -> None:
    updater_main.wait_for_exit = lambda pid, timeout: True
    updater_main.start_app = lambda d, exe: object()
    updater_main._stop = lambda process: None
    updater_main.time.sleep = lambda s: None


def test_rollback_goes_back_and_keeps_new_data() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        install, staging = _install_layout(Path(tmp))
        _fake_updater_runs()
        assert updater_main.run(_plan(install, staging), health=lambda *a: True)
        # Na versão nova alguém cadastrou: isso não pode se perder ao voltar.
        (install / "data" / "acessopiscinas.db").write_text("banco com cadastro novo")

        launched: list[tuple[Path, str]] = []
        updater.RUNTIME_DIR = install
        updater.UPDATE_DIR = install / "_update"
        updater.VERSION = "1.2.0"
        updater.enabled_reason = lambda: ""
        updater._launch_updater = lambda st, version: launched.append((st, version))
        updater._close_for_update = lambda: None
        updater._installing = False

        info = updater.rollback_info()
        assert info["available"] and info["version"] == "1.0.0", info
        assert updater.rollback() == "1.0.0"
        rollback_staging, version = launched[0]
        assert version == "1.0.0"
        assert not (rollback_staging / "data").exists(), "banco não vai na troca"
        assert not (rollback_staging / ".env").exists() and not (rollback_staging / "env.txt").exists()
        assert not (rollback_staging / "_update").exists()

        plan = _plan(install, rollback_staging)
        plan.from_version, plan.to_version = "1.2.0", "1.0.0"
        assert updater_main.run(plan, health=lambda *a: True)
        assert (install / "AcessoPiscinas.exe").read_text() == "velho"
        assert (install / "_internal" / "lib.dll").read_text() == "lib velha"
        assert (install / "data" / "acessopiscinas.db").read_text() == "banco com cadastro novo"
        assert (install / ".env").read_text() == "DEVICE_PASSWORD=segredo"
        updater._installing = False


def test_rollback_without_backup_is_refused() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        updater.RUNTIME_DIR = Path(tmp)
        updater.UPDATE_DIR = Path(tmp) / "_update"
        updater.enabled_reason = lambda: ""
        assert updater.rollback_info()["available"] is False
        try:
            updater.rollback()
        except updater.UpdateError:
            pass
        else:
            raise AssertionError("sem cópia guardada não há para onde voltar")


def _check_env(tmp: Path) -> tuple[PhotoDevice, FakeClient, Path]:
    device = PhotoDevice("http://facial-c")
    device.next_id = 100
    client = FakeClient(device)
    registration_check.DeviceFleet = lambda: ic.DeviceFleet([client])  # noqa: E731
    homem = _picture(tmp / "check_homem.jpg", 0)
    client.register_member("Homem", homem, registration="H1", image_ready=True)
    photo = _picture(tmp / "check_teste.jpg", 1)
    registration_check._state.clear()
    registration_check._state.update({"running": True, "steps": [], "changed": []})
    return device, client, photo


def test_registration_check_happy_path(tmp: Path) -> None:
    device, _client, photo = _check_env(tmp)
    # Sobra de um teste que parou no meio: sai antes de começar.
    device.users["90"] = {"ID": "90", "UserID": registration_check.TEST_REGISTRATION, "Name": "Teste", "FaceID": "0"}
    registration_check._run(photo)
    state = registration_check.status()
    assert state["ok"] is True, state
    assert not state["running"]
    assert device._by_userid(registration_check.TEST_REGISTRATION) is None, "o usuário de teste sai do facial"
    assert device._by_userid("H1"), "os outros ficam"
    assert not photo.exists(), "a foto de teste é apagada"
    labels = [step["label"] for step in state["steps"]]
    assert any("Cadastrar" in label for label in labels) and any("Renovar" in label for label in labels)


def test_registration_check_reports_changed_face(tmp: Path) -> None:
    device, _client, photo = _check_env(tmp)
    face_homem = device._by_userid("H1")["FaceID"]
    original_enroll = device._enroll

    def enroll_and_damage(user: dict, jpeg: bytes) -> None:
        original_enroll(user, jpeg)
        if user["UserID"] == registration_check.TEST_REGISTRATION:
            device.templates[face_homem] = b"modelo:estragado"

    device._enroll = enroll_and_damage
    registration_check._run(photo)
    state = registration_check.status()
    assert state["ok"] is False
    assert any("Homem" in line for line in state["changed"]), state["changed"]
    assert device._by_userid(registration_check.TEST_REGISTRATION) is None


def main() -> None:
    test_rollback_goes_back_and_keeps_new_data()
    test_rollback_without_backup_is_refused()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        test_registration_check_happy_path(root)
        test_registration_check_reports_changed_face(root)
    print("rollback and check ok")


if __name__ == "__main__":
    main()
