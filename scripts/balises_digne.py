import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from datetime import datetime, timezone
import requests
from gtts import gTTS

PIOUPIOU_ID = 2031
MF_STATION_ID = "04070009"
BULLETIN_STATION_ID = 4070009  # Identifiant attendu par le sketch ESP32

MF_TOKEN_URL = "https://portail-api.meteofrance.fr/token"
MF_API_URL = f"https://public-api.meteofrance.fr/public/DPObs/v2/station/infrahoraire-6m?id_station={MF_STATION_ID}&format=geojson"
MF_APP_ID = os.environ.get("MF_APP_ID", "").strip()

MAX_AGE_MINUTES = 30
SILENCE_DEBUT_MS = 500
HERE = Path(__file__).resolve().parent
DEFAULT_ROOT = HERE.parent if HERE.name == "scripts" else HERE
ROOT = Path(os.environ.get("GITHUB_WORKSPACE", str(DEFAULT_ROOT))).resolve()
os.chdir(ROOT)

MODEL = os.environ.get("PIPER_MODEL", r"C:\Piper\models\model.onnx" if os.name == "nt" else str(ROOT / "models/model.onnx"))
FFMPEG = os.environ.get("FFMPEG", r"C:\ffmpeg\bin\ffmpeg.exe" if os.name == "nt" else "ffmpeg")
PIPER_CMD = [os.environ.get("PIPER", r"C:\Piper\piper.exe")] if os.name == "nt" else [sys.executable, "-m", "piper"]
LOGFILE = ROOT / "balises_digne.log"

ABSENT_ANDRAN = "Balise de l'Andran, mesure non disponible."
ABSENT_MF = "Vent vallée Digne les Bains, mesure non disponible."
ABSENT_GLOBAL = f"{ABSENT_ANDRAN} {ABSENT_MF}"

TTS_ENGINE = os.environ.get("TTS_ENGINE", "gtts").lower()

DIRECTIONS = [
    "nord", "nord nord èst", "nord èst", "èst nord èst",
    "èst", "èst sud èst", "sud èst", "sud sud èst",
    "sud", "sud sud ouest", "sud ouest", "ouest sud ouest",
    "ouest", "ouest nord ouest", "nord ouest", "nord nord ouest"
]

DIRECTIONS_GTTS = [
    "nord", "nord-nord-est", "nord-est", "este-nord-est",
    "este", "este-sud-est", "sud-est", "sud-sud-est",
    "sud", "sud-sud-ouest", "sud-ouest", "ouest-sud-ouest",
    "ouest", "ouest-nord-ouest", "nord-ouest", "nord-nord-ouest"
]

def log(message):
    if LOGFILE.exists() and LOGFILE.stat().st_size >= 100 * 1024:
        lines = LOGFILE.read_text(encoding="utf-8").splitlines(True)
        LOGFILE.write_text("".join(lines[len(lines)//2:]), encoding="utf-8")
    line = f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC] {message}"
    print(line, flush=True)
    with LOGFILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")

def audio_piper(phrase, destination):
    wav = ROOT / "BalisesDigne.wav"
    tmp = ROOT / "BalisesDigne_tmp.wav"
    try:
        subprocess.run(PIPER_CMD + ["--model", MODEL, "--length_scale", "1.6", "--output_file", str(wav)], input=phrase + "\n", text=True, encoding="utf-8", check=True, timeout=120)
        subprocess.run([FFMPEG, "-y", "-i", str(wav), "-af", f"adelay={SILENCE_DEBUT_MS}:all=1", str(tmp)], check=True, timeout=60)
        subprocess.run([FFMPEG, "-y", "-i", str(tmp), "-ac", "1", "-ar", "22050", "-codec:a", "libmp3lame", "-b:a", "48k", str(destination)], check=True, timeout=60)
        if not destination.exists() or destination.stat().st_size < 512:
            raise RuntimeError("MP3 absent ou trop petit")
    finally:
        wav.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)

def audio_gtts(phrase, destination):
    raw = ROOT / "BalisesDigne_gtts.mp3"
    tmp = ROOT / "BalisesDigne_tmp.wav"
    try:
        derniere = None
        for essai in range(1, 4):
            try:
                gTTS(text=phrase, lang="fr").save(str(raw))
                derniere = None
                break
            except Exception as exc:
                derniere = exc
                log(f"gTTS essai {essai} echoue : {exc}")
                time.sleep(3 * essai)
        if derniere is not None:
            raise derniere
        subprocess.run([FFMPEG, "-y", "-i", str(raw), "-af", f"adelay={SILENCE_DEBUT_MS}:all=1", str(tmp)], check=True, timeout=60)
        subprocess.run([FFMPEG, "-y", "-i", str(tmp), "-ac", "1", "-ar", "22050", "-codec:a", "libmp3lame", "-b:a", "48k", str(destination)], check=True, timeout=60)
        if not destination.exists() or destination.stat().st_size < 512:
            raise RuntimeError("MP3 absent ou trop petit")
    finally:
        raw.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)

def phrase_piper(phrase):
    for gtts_dir, piper_dir in sorted(zip(DIRECTIONS_GTTS, DIRECTIONS), key=lambda p: -len(p[0])):
        phrase = phrase.replace(f", {gtts_dir},", f", {piper_dir},")
    return phrase

def audio(phrase, destination):
    if TTS_ENGINE == "gtts":
        try:
            audio_gtts(phrase, destination)
            log("Voix : Google gTTS")
            return
        except Exception as exc:
            log(f"gTTS indisponible ({exc}), repli sur Piper")
            phrase = phrase_piper(phrase)
    audio_piper(phrase, destination)
    log("Voix : Piper")

def atomic_text(path, value):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(value, encoding="utf-8")
    os.replace(tmp, path)

def formater_direction(heading):
    liste = DIRECTIONS_GTTS if TTS_ENGINE == "gtts" else DIRECTIONS
    return liste[int(heading / 22.5 + 0.5) % 16]

def lire_pioupiou(now):
    try:
        log(f"Lecture balise WindBird {PIOUPIOU_ID}")
        r = requests.get(f"http://api.pioupiou.fr/v1/live/{PIOUPIOU_ID}", timeout=(10, 15))
        r.raise_for_status()
        m = r.json()["data"]["measurements"]
        dt = datetime.fromisoformat(m["date"].replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ValueError("Date Pioupiou sans fuseau")
        measured = int(dt.timestamp())
        age = (now - dt).total_seconds()
        heading, wind, gust = [float(m[k]) for k in ("wind_heading", "wind_speed_avg", "wind_speed_max")]
        if not all(math.isfinite(v) for v in (heading, wind, gust)):
            raise ValueError("Valeur Pioupiou non finie")
        if not (0 <= heading <= 360 and 0 <= wind <= gust <= 500):
            raise ValueError("Valeurs Pioupiou incoherentes")

        valid = 0 <= age <= MAX_AGE_MINUTES * 60
        log(f"[PIOU] Heure : {dt.astimezone(timezone.utc):%H:%M:%S UTC} (age {age/60:.1f} min) | Dir={heading:.0f} Vent={wind:.0f} Raf={gust:.0f}")
        if not valid:
            return False, 0, ABSENT_ANDRAN
        direction = formater_direction(heading)
        phrase = f"Balise de l'Andran, {direction}, {round(wind)} kilomètre heure, {round(gust)} maximum."
        return True, measured, phrase
    except Exception as exc:
        log(f"[PIOU] Erreur : {exc}")
        return False, 0, ABSENT_ANDRAN

def lire_meteo_france(now):
    try:
        if not MF_APP_ID:
            raise RuntimeError("Secret MF_APP_ID absent")
        log(f"Lecture station Meteo-France {MF_STATION_ID}")

        r_tok = requests.post(
            MF_TOKEN_URL,
            headers={"Authorization": f"Basic {MF_APP_ID}"},
            data={"grant_type": "client_credentials"},
            timeout=(10, 15)
        )
        r_tok.raise_for_status()
        jwt = r_tok.json().get("access_token")
        if not jwt:
            raise ValueError("Token JWT vide")

        r_obs = requests.get(
            MF_API_URL,
            headers={"Authorization": f"Bearer {jwt}", "accept": "application/json"},
            timeout=(10, 15)
        )
        r_obs.raise_for_status()
        doc = r_obs.json()

        if isinstance(doc, list):
            props = doc[-1]["properties"]
        elif "features" in doc and doc["features"]:
            props = doc["features"][-1]["properties"]
        else:
            props = doc["properties"]

        val_time = props.get("validity_time") or props.get("reference_time")
        if not val_time:
            raise ValueError("Horodatage Meteo-France absent")
        dt = datetime.fromisoformat(val_time.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ValueError("Date Meteo-France sans fuseau")

        measured = int(dt.timestamp())
        age = (now - dt).total_seconds()

        if props.get("dd") is None or props.get("ff") is None:
            raise ValueError("Champs dd ou ff nulls")

        heading = float(props["dd"])
        wind = float(props["ff"]) * 3.6

        if props.get("raf10") is not None:
            gust = float(props["raf10"]) * 3.6
        elif props.get("raf") is not None:
            gust = float(props["raf"]) * 3.6
        else:
            gust = wind

        if not all(math.isfinite(v) for v in (heading, wind, gust)):
            raise ValueError("Valeur Meteo-France non finie")
        if not (0 <= heading <= 360 and 0 <= wind <= 500 and 0 <= gust <= 500):
            raise ValueError("Valeurs Meteo-France incoherentes")

        valid = 0 <= age <= MAX_AGE_MINUTES * 60
        log(f"[MF] Heure : {dt.astimezone(timezone.utc):%H:%M:%S UTC} (age {age/60:.1f} min) | Dir={heading:.0f} Vent={wind:.1f} Raf={gust:.1f}")
        if not valid:
            return False, 0, ABSENT_MF

        direction = formater_direction(heading)
        phrase = f"Vent vallée Digne les Bains, {direction}, {round(wind)} kilomètre heure, {round(gust)} maximum."
        return True, measured, phrase
    except Exception as exc:
        log(f"[MF] Erreur : {exc}")
        return False, 0, ABSENT_MF

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--local-message", action="store_true")
    args = parser.parse_args()
    if args.local_message:
        audio(ABSENT_GLOBAL, ROOT / "indisponible.mp3")
        print("Message local genere : indisponible.mp3")
        return

    log("===== DEMARRAGE BALISES DIGNE =====")
    now = datetime.now(timezone.utc)

    p_valid, p_epoch, p_phrase = lire_pioupiou(now)
    mf_valid, mf_epoch, mf_phrase = lire_meteo_france(now)

    valid = p_valid or mf_valid
    epochs_valides = [e for ok, e in ((p_valid, p_epoch), (mf_valid, mf_epoch)) if ok and e > 0]
    measured = min(epochs_valides) if epochs_valides else 0

    phrase = f"{p_phrase} {mf_phrase}"
    log(f"Bulletin valide={valid} | measurement_epoch={measured}")
    log(f"Phrase : {phrase}")

    pending = ROOT / "BalisesDigne.pending.mp3"
    try:
        audio(phrase, pending)
        content = pending.read_bytes()
        meta = {
            "schema": 1,
            "station_id": BULLETIN_STATION_ID,
            "valid": valid,
            "measurement_epoch": measured,
            "generated_epoch": int(datetime.now(timezone.utc).timestamp()),
            "max_age_seconds": MAX_AGE_MINUTES * 60,
            "mp3_bytes": len(content),
            "mp3_sha256": hashlib.sha256(content).hexdigest()
        }
        os.replace(pending, ROOT / "BalisesDigne.mp3")
        atomic_text(ROOT / "phrase.txt", phrase)
        atomic_text(ROOT / "bulletin.json", json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        log(f"MP3 genere avec succes ({len(content)} octets)")
        log("===== FIN NORMALE =====")
    finally:
        pending.unlink(missing_ok=True)

if __name__ == "__main__":
    main()
