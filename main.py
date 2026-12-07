from contextlib import asynccontextmanager
import json
import os
import shutil
import struct
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from PIL import Image
from neonize.client import NewClient
from neonize.events import ConnectedEv, DisconnectedEv
from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message, StickerMessage
from neonize.utils.enum import MediaType
from neonize.utils.jid import build_jid

BASE_DIR = Path(__file__).resolve().parent
SESSION_DIR = BASE_DIR / "session"
SESSION_DIR.mkdir(parents=True, exist_ok=True)
SESSION_DB = str(SESSION_DIR / "whatsapp_session.sqlite3")

client = NewClient(SESSION_DB)
is_connected = False


@client.event(ConnectedEv)
def on_connected(_: NewClient, __: ConnectedEv):
    global is_connected
    is_connected = True
    print("\n[WhatsApp] Sesión conectada y lista en http://0.0.0.0:8000\n")


@client.event(DisconnectedEv)
def on_disconnected(_: NewClient, __: DisconnectedEv):
    global is_connected
    is_connected = False
    print("\n[WhatsApp] Sesión desconectada.\n")


def iniciar_cliente_wa():
    """Ejecuta el loop de conexión de Neonize en un hilo dedicado."""
    client.connect()


@asynccontextmanager
async def lifespan(app: FastAPI):
    thread = threading.Thread(target=iniciar_cliente_wa, daemon=True)
    thread.start()
    yield


app = FastAPI(title="Batdev AudioSticker Generator API", lifespan=lifespan)


def get_attr_flex(obj, *names):
    """Obtiene un atributo probando variantes PascalCase / camelCase / snake_case."""
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    raise AttributeError(f"Ninguno de los atributos {names} existe en {type(obj).__name__}: {dir(obj)}")


def set_proto_field(proto_msg, value, *candidate_names):
    """Asigna un campo en un mensaje Protobuf probando variantes de nombre."""
    fields = proto_msg.DESCRIPTOR.fields_by_name
    for name in candidate_names:
        if name in fields:
            setattr(proto_msg, name, value)
            return name
    return None


def inyectar_exif_sticker(webp_path: str, pack_name: str, author: str):
    """Inyecta el chunk EXIF que exige WhatsApp para reconocer el WebP como sticker."""
    metadata = {
        "sticker-pack-id": "lat.batdev.audiostickers.local",
        "sticker-pack-name": pack_name,
        "sticker-pack-publisher": author,
        "emojis": ["🔊"],
    }
    exif_attr = bytes.fromhex("49492A00080000000100415707000000000016000000")
    json_bytes = json.dumps(metadata, ensure_ascii=False).encode("utf-8")
    exif_payload = exif_attr + json_bytes
    exif_payload = (
        exif_payload[:14]
        + struct.pack("<I", len(json_bytes))
        + exif_payload[18:]
    )

    with Image.open(webp_path) as img:
        img.save(webp_path, format="WEBP", exif=exif_payload, lossless=True, save_all=True)


def procesar_medios(
    visual_path: str,
    audio_path: Optional[str],
    work_dir: str,
    es_animado: bool,
    duracion_max: int,
    pack_name: str,
    author: str,
) -> tuple[str, bytes, bytes, int]:
    webp_out = os.path.join(work_dir, "sticker.webp")
    ogg_out = os.path.join(work_dir, "audio.ogg")

    filtro_escala = (
        "scale=512:512:force_original_aspect_ratio=decrease,"
        "pad=512:512:(ow-iw)/2:(oh-ih)/2:color=0x00000000"
    )

    if es_animado:
        cmd_webp = [
            "ffmpeg", "-y", "-i", visual_path,
            "-t", str(duracion_max),
            "-vf", f"fps=15,{filtro_escala}",
            "-c:v", "libwebp", "-lossless", "0", "-q:v", "65",
            "-loop", "0", "-an", webp_out
        ]
    else:
        cmd_webp = [
            "ffmpeg", "-y", "-i", visual_path,
            "-vf", filtro_escala,
            "-c:v", "libwebp", "-lossless", "1", webp_out
        ]

    subprocess.run(cmd_webp, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    inyectar_exif_sticker(webp_out, pack_name, author)

    fuente_audio = audio_path if audio_path else visual_path
    cmd_ogg = [
        "ffmpeg", "-y", "-i", fuente_audio,
        "-t", str(duracion_max),
        "-vn", "-c:a", "libopus", "-b:a", "24k", "-ac", "1", "-ar", "16000",
        ogg_out
    ]
    subprocess.run(cmd_ogg, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    probe = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", ogg_out
        ],
        capture_output=True, text=True, check=True
    )
    segundos = max(1, min(duracion_max, round(float(probe.stdout.strip() or duracion_max))))

    return webp_out, Path(webp_out).read_bytes(), Path(ogg_out).read_bytes(), segundos


@app.get("/status")
def status():
    return {
        "connected": is_connected,
        "sticker_fields": list(StickerMessage.DESCRIPTOR.fields_by_name.keys()),
    }


@app.post("/generate-sticker")
async def generate_sticker(
    phone: str = Form(..., description="Número destino con código de país, sin '+' (ej: 584121234567)"),
    visual: UploadFile = File(..., description="Imagen (PNG/JPG/WEBP) o video corto (MP4/GIF)"),
    audio: Optional[UploadFile] = File(None, description="Audio opcional (MP3/OGG/WAV). Si se omite, se extrae del video."),
    pack_name: str = Form("Batdev Stickers"),
    author: str = Form("Batdev"),
    max_seconds: int = Form(5),
):
    if not is_connected:
        raise HTTPException(status_code=503, detail="WhatsApp no conectado. Escanea el QR en la terminal.")

    work_dir = tempfile.mkdtemp(prefix="sticker_")
    try:
        visual_ext = Path(visual.filename or "input.png").suffix.lower()
        visual_path = os.path.join(work_dir, f"in_visual{visual_ext}")
        with open(visual_path, "wb") as f:
            shutil.copyfileobj(visual.file, f)

        audio_path = None
        if audio and audio.filename:
            audio_ext = Path(audio.filename).suffix.lower()
            audio_path = os.path.join(work_dir, f"in_audio{audio_ext}")
            with open(audio_path, "wb") as f:
                shutil.copyfileobj(audio.file, f)

        es_animado = visual_ext in {".mp4", ".mov", ".webm", ".gif", ".mkv"}

        webp_path, webp_bytes, ogg_bytes, segundos = procesar_medios(
            visual_path=visual_path,
            audio_path=audio_path,
            work_dir=work_dir,
            es_animado=es_animado,
            duracion_max=min(max_seconds, 10),
            pack_name=pack_name,
            author=author,
        )

        # 1. Construir el Message base con build_sticker_message pasando solo webp_bytes
        if hasattr(client, "build_sticker_message"):
            msg = client.build_sticker_message(webp_bytes)
            sticker_msg = msg.stickerMessage
        else:
            up_sticker = client.upload(webp_bytes, MediaType.MediaImage)
            sticker_msg = StickerMessage()
            set_proto_field(sticker_msg, get_attr_flex(up_sticker, "url", "URL"), "URL", "url")
            set_proto_field(sticker_msg, get_attr_flex(up_sticker, "DirectPath", "directPath", "direct_path"), "directPath", "DirectPath", "direct_path")
            set_proto_field(sticker_msg, get_attr_flex(up_sticker, "MediaKey", "mediaKey", "media_key"), "mediaKey", "MediaKey", "media_key")
            set_proto_field(sticker_msg, get_attr_flex(up_sticker, "FileSHA256", "fileSha256", "file_sha256"), "fileSHA256", "fileSha256", "FileSHA256", "file_sha256")
            set_proto_field(sticker_msg, get_attr_flex(up_sticker, "FileEncSHA256", "fileEncSha256", "file_enc_sha256"), "fileEncSHA256", "fileEncSha256", "FileEncSHA256", "file_enc_sha256")
            set_proto_field(sticker_msg, int(get_attr_flex(up_sticker, "FileLength", "fileLength", "file_length")), "fileLength", "FileLength", "file_length")
            set_proto_field(sticker_msg, "image/webp", "mimetype", "Mimetype")
            set_proto_field(sticker_msg, 512, "width", "Width")
            set_proto_field(sticker_msg, 512, "height", "Height")
            set_proto_field(sticker_msg, es_animado, "isAnimated", "IsAnimated", "is_animated")
            msg = Message(stickerMessage=sticker_msg)

        # 2. Subir audio y acoplarlo al campo audioMessage de StickerMessage
        up_audio = client.upload(ogg_bytes, MediaType.MediaAudio)
        audio_attached = False
        sticker_fields = StickerMessage.DESCRIPTOR.fields_by_name

        for candidate_audio_field in ("audioMessage", "audioData", "AudioData", "audio_data"):
            if candidate_audio_field in sticker_fields:
                audio_submsg = getattr(sticker_msg, candidate_audio_field)
                set_proto_field(audio_submsg, get_attr_flex(up_audio, "url", "URL"), "URL", "url")
                set_proto_field(audio_submsg, get_attr_flex(up_audio, "DirectPath", "directPath", "direct_path"), "directPath", "DirectPath", "direct_path")
                set_proto_field(audio_submsg, get_attr_flex(up_audio, "MediaKey", "mediaKey", "media_key"), "mediaKey", "MediaKey", "media_key")
                set_proto_field(audio_submsg, get_attr_flex(up_audio, "FileSHA256", "fileSha256", "file_sha256"), "fileSHA256", "fileSha256", "FileSHA256", "file_sha256")
                set_proto_field(audio_submsg, get_attr_flex(up_audio, "FileEncSHA256", "fileEncSha256", "file_enc_sha256"), "fileEncSHA256", "fileEncSha256", "FileEncSHA256", "file_enc_sha256")
                set_proto_field(audio_submsg, int(get_attr_flex(up_audio, "FileLength", "fileLength", "file_length")), "fileLength", "FileLength", "file_length")
                set_proto_field(audio_submsg, "audio/ogg; codecs=opus", "mimetype", "Mimetype")
                set_proto_field(audio_submsg, segundos, "seconds", "Seconds")
                set_proto_field(audio_submsg, False, "PTT", "ptt")
                audio_attached = True
                break

        jid = build_jid(phone.strip().lstrip("+"))
        resp = client.send_message(jid, msg)

        return {
            "status": "sent",
            "to": phone,
            "animated": es_animado,
            "duration_seconds": segundos,
            "audio_attached": audio_attached,
            "message_id": getattr(resp, "ID", None),
        }

    except subprocess.CalledProcessError:
        raise HTTPException(status_code=400, detail="Error de FFmpeg al procesar la imagen/video o el audio.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)