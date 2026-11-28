"""Teste de cadastro no facial de verdade, pelo botão do ADM.

Faz o mesmo caminho do balcão com um usuário de teste: cadastra nos faciais
configurados, renova e apaga. Cronometra cada passo e o export de cada
facial. Antes e depois, lê o modelo do rosto de todos os outros usuários:
se o de alguém mudou ou sumiu, o nome aparece no resultado para ser refeito.

Não grava nada no banco deste PC (o outro PC não fica sabendo) e o usuário de
teste sempre sai do facial no final, mesmo se um passo falhar.
"""

from __future__ import annotations

import hashlib
import logging
import tarfile
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Optional

from app import updater
from app.intelbras_client import DeviceError, DeviceFleet, IntelbrasClient, _clean_face_id

logger = logging.getLogger(__name__)

# Fixa: um teste que parou no meio é apagado no começo do próximo.
TEST_REGISTRATION = "APCADTESTE"
TEST_NAME = "Teste do sistema"

_lock = threading.Lock()
_state: dict[str, Any] = {"running": False}


def status() -> dict[str, Any]:
    with _lock:
        return {
            **_state,
            "steps": [dict(item) for item in _state.get("steps", [])],
            "changed": list(_state.get("changed", [])),
        }


def _step(label: str, *, ok: Optional[bool] = None, seconds: Optional[float] = None, detail: str = "") -> int:
    with _lock:
        _state.setdefault("steps", []).append(
            {"label": label, "ok": ok, "seconds": seconds, "detail": detail}
        )
        return len(_state["steps"]) - 1


def _finish_step(index: int, *, ok: bool, seconds: Optional[float] = None, detail: str = "") -> None:
    with _lock:
        _state["steps"][index].update({"ok": ok, "seconds": seconds, "detail": detail})


def _timed(label: str, fn):
    """Roda um passo, mostra na tela enquanto roda e devolve (ok, resultado)."""
    index = _step(label)
    started = time.monotonic()
    try:
        result = fn()
    except Exception as exc:  # noqa: BLE001 — o passo que falhou aparece na tela
        logger.exception("Teste de cadastro: %s falhou", label)
        _finish_step(index, ok=False, seconds=round(time.monotonic() - started, 1), detail=str(exc))
        return False, None
    _finish_step(index, ok=True, seconds=round(time.monotonic() - started, 1))
    return True, result


def snapshot(client: IntelbrasClient) -> tuple[dict[str, tuple[str, str, str]], int]:
    """Por matrícula: (nome, FaceID, modelo do rosto). E o tamanho do export em bytes."""
    raw = client._export_archive()
    users: dict[str, tuple[str, str, str]] = {}
    with tarfile.open(fileobj=BytesIO(raw), mode="r:gz") as archive:
        try:
            xml_member = archive.extractfile("faceIDs/userdata.xml")
        except KeyError:
            return {}, len(raw)
        if xml_member is None:
            return {}, len(raw)
        keys = ET.fromstring(xml_member.read()).findall("Key")
        models: dict[str, Any] = {}
        for item in sorted(archive.getmembers(), key=lambda entry: entry.name):
            parts = item.name.split("/")
            if not (item.isfile() and item.size > 0 and len(parts) >= 3 and parts[0] == "faceIDs" and "-" in parts[1]):
                continue
            fileobj = archive.extractfile(item)
            if fileobj is not None:
                models.setdefault(parts[1], hashlib.sha256()).update(fileobj.read())
    digests = {folder: value.hexdigest() for folder, value in models.items()}
    for key in keys:
        reg = str(key.get("UserID") or "")
        face_id = _clean_face_id(key.get("FaceID"))
        prefix = f"{face_id}-"
        model = "|".join(sorted(d for folder, d in digests.items() if face_id and folder.startswith(prefix)))
        users[reg] = (str(key.get("Name") or reg), face_id, model)
    return users, len(raw)


def changed_users(
    before: dict[str, tuple[str, str, str]],
    after: dict[str, tuple[str, str, str]],
) -> list[str]:
    """Quem não é o teste e saiu, mudou de FaceID ou teve o modelo do rosto mudado."""
    changed = []
    for reg, (name, face_id, model) in before.items():
        if reg == TEST_REGISTRATION:
            continue
        now = after.get(reg)
        if now is None:
            changed.append(f"{name} ({reg}): saiu do facial")
        elif now[1] != face_id:
            changed.append(f"{name} ({reg}): FaceID mudou de {face_id or '—'} para {now[1] or '—'}")
        elif now[2] != model:
            changed.append(f"{name} ({reg}): o modelo do rosto mudou")
    return changed


def _remove_test_user(clients: list[IntelbrasClient]) -> list[str]:
    errors = []
    for client in clients:
        try:
            client.delete_user(registration=TEST_REGISTRATION)
        except DeviceError as exc:
            errors.append(f"{client.base_url}: {exc}")
    return errors


def _run(photo: Path) -> None:
    fleet = DeviceFleet()
    clients = fleet.clients
    try:
        with updater.busy_operation():
            # Sobra de um teste que parou no meio.
            leftovers = _remove_test_user(clients)
            if leftovers:
                _step("Apagar teste anterior", ok=False, detail="; ".join(leftovers))
                return

            before: dict[str, dict[str, tuple[str, str, str]]] = {}
            for client in clients:
                ok, result = _timed(f"Ler o export de {client.base_url}", lambda c=client: snapshot(c))
                if not ok:
                    return
                users, size = result
                before[client.base_url] = users
                with _lock:
                    _state["steps"][-1]["detail"] = f"{len(users)} usuários, {size / 1_048_576:.1f} MB"

            ok, _created = _timed(
                "Cadastrar (como no balcão, nos dois faciais)",
                lambda: fleet.register_member(TEST_NAME, photo, registration=TEST_REGISTRATION),
            )
            if ok:
                _timed(
                    "Renovar (OK do exame)",
                    lambda: fleet.renew_member(
                        name=TEST_NAME, registration=TEST_REGISTRATION, image_path=photo
                    ),
                )
            _timed("Apagar o usuário de teste", lambda: fleet.delete_user(registration=TEST_REGISTRATION))

            changed: list[str] = []
            for client in clients:
                ok, result = _timed(
                    f"Conferir os outros rostos em {client.base_url}", lambda c=client: snapshot(c)
                )
                if not ok:
                    continue
                found = changed_users(before[client.base_url], result[0])
                changed.extend(f"{client.base_url}: {line}" for line in found)
                with _lock:
                    _state["steps"][-1]["ok"] = not found
                    _state["steps"][-1]["detail"] = (
                        f"{len(found)} rosto(s) mudaram" if found else "nenhum outro rosto mudou"
                    )
            with _lock:
                _state["changed"] = changed
    except updater.Busy as exc:
        _step("Começar", ok=False, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.exception("Teste de cadastro parou")
        _step("Teste", ok=False, detail=f"Parou: {exc}")
    finally:
        left = _remove_test_user(clients)
        if left:
            _step("Apagar o usuário de teste (de novo)", ok=False, detail="; ".join(left))
        photo.unlink(missing_ok=True)
        with _lock:
            steps = _state.get("steps", [])
            _state["ok"] = bool(steps) and all(item.get("ok") for item in steps) and not _state.get("changed")
            _state["running"] = False
            _state["finished_at"] = datetime.now().isoformat(timespec="seconds")


def start(photo: Path) -> tuple[bool, str]:
    from app import face_fix, facial_reset

    if facial_reset.status().get("running"):
        return False, "Espere o \"Refazer faciais do zero\" terminar."
    if face_fix.status().get("running"):
        return False, "Espere o \"Corrigir tudo\" terminar."
    with _lock:
        if _state.get("running"):
            return False, "O teste de cadastro já está rodando."
        _state.clear()
        _state.update(
            {
                "running": True,
                "ok": None,
                "steps": [],
                "changed": [],
                "started_at": datetime.now().isoformat(timespec="seconds"),
                "finished_at": None,
            }
        )
    threading.Thread(target=_run, args=(photo,), name="registration-check", daemon=True).start()
    return True, "Testando o cadastro."
