"""Testa o conflito passageiro de FaceID e a renovação com um export só.

Caso real: logo depois do cadastro o facial às vezes mostra o rosto novo no
FaceID do último cadastrado e, segundos depois, no dele. Antes isso já dava
"conflito" e era preciso apertar Cadastrar de novo.
"""

from __future__ import annotations

import sys
import tempfile
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx
from PIL import Image, ImageDraw

from test_face_and_block import FakeClient  # noqa: E402 — monta o ambiente de teste
from test_face_id_conflict import PhotoDevice  # noqa: E402

import app.config as config
import app.db as db
import app.intelbras_client as ic


class GlitchDevice(PhotoDevice):
    """Facial que, nas primeiras leituras do export, mostra um usuário no FaceID de outro."""

    def __init__(self, url: str = "http://facial-g") -> None:
        super().__init__(url)
        self.glitch_reg = ""
        self.glitch_face = ""
        self.glitch_reads = 0
        # True: depois da leitura com conflito o facial grava outro modelo no FaceID do outro.
        self.overwrite_after_glitch = False
        self.exports = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/user/export":
            self.exports += 1
        return super().handler(request)

    def _export(self) -> bytes:
        user = self._by_userid(self.glitch_reg) if self.glitch_reg else None
        if user is None or self.glitch_reads <= 0:
            return super()._export()
        self.glitch_reads -= 1
        real = user["FaceID"]
        user["FaceID"] = self.glitch_face
        try:
            return super()._export()
        finally:
            user["FaceID"] = real
            if self.overwrite_after_glitch:
                self.templates[self.glitch_face] = b"modelo:rosto-de-outra-pessoa"


def _picture(path: Path, variant: int) -> Path:
    """Fotos bem diferentes entre si, para a comparação do dHash enxergar."""
    img = Image.new("RGB", (480, 640), (200, 200, 200))
    draw = ImageDraw.Draw(img)
    if variant == 0:
        draw.rectangle((0, 320, 480, 640), fill=(20, 20, 20))
        draw.ellipse((300, 30, 450, 180), fill=(250, 250, 250))
    else:
        draw.rectangle((0, 0, 220, 640), fill=(20, 20, 20))
        draw.ellipse((60, 400, 200, 600), fill=(90, 90, 90))
    img.save(path, format="JPEG", quality=92)
    return ic.prepare_face_photo(path)


def _env(tmp: Path, name: str) -> tuple[GlitchDevice, FakeClient]:
    config.DB_PATH = tmp / f"{name}.db"
    db.DB_PATH = config.DB_PATH
    db.init_db()
    device = GlitchDevice()
    device.next_id = 100
    return device, FakeClient(device)


def _homem(tmp: Path, device: GlitchDevice, client: FakeClient, *, in_db: bool = True) -> str:
    photo = _picture(tmp / f"homem_{device.next_id}.jpg", 0)
    client.register_member("Homem", photo, registration="H1", image_ready=True)
    if in_db:
        db.create_member(
            name="Homem", registration="H1", device_user_id=None, photo_path=str(photo),
            expires_at=datetime.now() + timedelta(days=10), pool="termica",
        )
    return device._by_userid("H1")["FaceID"]


def test_passing_conflict_is_accepted(tmp: Path) -> None:
    device, client = _env(tmp, "passageiro")
    face_homem = _homem(tmp, device, client)
    device.glitch_reg, device.glitch_face, device.glitch_reads = "S1", face_homem, 1

    socia = _picture(tmp / "socia.jpg", 1)
    created = client.register_member("Socia", socia, registration="S1", image_ready=True)
    assert created.face_ok
    s1 = device._by_userid("S1")
    assert s1 and s1["FaceID"] != face_homem, "Sócia fica no FaceID dela"
    assert device._by_userid("H1")["FaceID"] == face_homem, "Homem fica como estava"


def test_conflict_that_stays_is_refused(tmp: Path) -> None:
    device, client = _env(tmp, "fica")
    face_homem = _homem(tmp, device, client)
    device.glitch_reg, device.glitch_face, device.glitch_reads = "S1", face_homem, 99

    try:
        client.register_member("Socia", _picture(tmp / "socia_f.jpg", 1), registration="S1", image_ready=True)
    except ic.FaceIDConflict as exc:
        assert exc.others == ["H1"], exc.others
    else:
        raise AssertionError("conflito que se repete precisa dar erro")
    assert device._by_userid("S1") is None, "cadastro com conflito sai do facial"


def test_passing_conflict_with_other_photo_changed_is_refused(tmp: Path) -> None:
    device, client = _env(tmp, "foto_trocada")
    face_homem = _homem(tmp, device, client)
    socia = _picture(tmp / "socia_t.jpg", 1)
    device.glitch_reg, device.glitch_face, device.glitch_reads = "S1", face_homem, 1
    # O facial gravou a foto da Sócia no FaceID do Homem: os rostos se misturaram.
    original_enroll = device._enroll

    def enroll_and_mix(user: dict, jpeg: bytes) -> None:
        original_enroll(user, jpeg)
        if user["UserID"] == "S1":
            device.photos[face_homem] = jpeg

    device._enroll = enroll_and_mix
    try:
        client.register_member("Socia", socia, registration="S1", image_ready=True)
    except ic.FaceIDConflict:
        pass
    else:
        raise AssertionError("foto do outro trocada no facial não pode virar cadastro ok")
    assert device._by_userid("S1") is None


def test_passing_conflict_with_other_model_changed_is_refused(tmp: Path) -> None:
    device, client = _env(tmp, "modelo_trocado")
    face_homem = _homem(tmp, device, client)
    # A foto do Homem fica igual, mas o modelo do rosto dele muda depois do conflito.
    device.glitch_reg, device.glitch_face, device.glitch_reads = "S1", face_homem, 1
    device.overwrite_after_glitch = True
    try:
        client.register_member("Socia", _picture(tmp / "socia_m.jpg", 1), registration="S1", image_ready=True)
    except ic.FaceIDConflict:
        pass
    else:
        raise AssertionError("modelo do outro mudou: não pode virar cadastro ok")
    assert device._by_userid("S1") is None


def test_passing_conflict_without_photo_to_compare_is_refused(tmp: Path) -> None:
    device, client = _env(tmp, "sem_foto")
    face_homem = _homem(tmp, device, client, in_db=False)
    device.glitch_reg, device.glitch_face, device.glitch_reads = "S1", face_homem, 1
    try:
        client.register_member("Socia", _picture(tmp / "socia_s.jpg", 1), registration="S1", image_ready=True)
    except ic.FaceIDConflict:
        pass
    else:
        raise AssertionError("sem foto para comparar, o conflito vale como antes")
    assert device._by_userid("S1") is None


def test_renew_unchanged_reads_export_once(tmp: Path) -> None:
    device, client = _env(tmp, "renovar")
    photo = _picture(tmp / "renova.jpg", 0)
    client.register_member("Clara", photo, registration="C1", image_ready=True)
    face = device._by_userid("C1")["FaceID"]
    device.exports = 0
    client.renew_member(name="Clara", registration="C1", image_path=photo)
    assert device.exports == 1, f"renovar sem mudança baixou o export {device.exports} vezes"
    assert device._by_userid("C1")["FaceID"] == face, "quem está certo no facial não é recriado"


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        test_passing_conflict_is_accepted(root)
        test_conflict_that_stays_is_refused(root)
        test_passing_conflict_with_other_photo_changed_is_refused(root)
        test_passing_conflict_with_other_model_changed_is_refused(root)
        test_passing_conflict_without_photo_to_compare_is_refused(root)
        test_renew_unchanged_reads_export_once(root)
    print("fast registration ok")


if __name__ == "__main__":
    main()
