from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path
from tkinter import BooleanVar, Menu, StringVar, Tk, filedialog, messagebox, ttk
from typing import Any, Iterable

import yt_dlp
from yt_dlp.version import __version__ as YTDLP_VERSION


APP_NAME = "VideoDownloader"
COLORS = {
    "background": "#F4F6F9",
    "surface": "#FFFFFF",
    "surface_light": "#EDF2F7",
    "row_alt": "#F7F9FC",
    "border": "#DCE3EB",
    "text": "#24364B",
    "muted": "#718096",
    "accent": "#1267F1",
    "accent_hover": "#2878F5",
    "accent_dark": "#DCEAFF",
    "danger": "#D64545",
    "success": "#1E8E5A",
}
BROWSERS = {
    "Aucune": None,
    "Chrome": "chrome",
    "Edge": "edge",
    "Firefox": "firefox",
    "Brave": "brave",
}
COOKIES_LABEL = "Cookies navigateur"
# Ordre de priorité identique à yt-dlp.
JS_RUNTIMES = ("deno", "node", "bun", "quickjs")
# Préférence d'affichage de la vue simplifiée : H.264 d'abord (le plus compatible).
CODEC_PRIORITY = {"H.264": 0, "VP9": 1, "AV1": 2}
# Préférence de yt-dlp quand il choisit lui-même le « meilleur » flux.
AUTO_CODEC_RANK = {"AV1": 3, "VP9": 2, "H.265": 1, "H.264": 0}
MAX_CONCURRENT_DOWNLOADS = 3
SELECTION_HINT = (
    "Ctrl ou Maj + clic pour choisir plusieurs formats · "
    "téléchargez uniquement les vidéos que vous êtes autorisé(e) à enregistrer."
)
PYPI_URL = "https://pypi.org/pypi/yt-dlp/json"
COLUMNS = (
    ("quality", "QUALITÉ", 170, "w"),
    ("resolution", "RÉSOLUTION", 110, "center"),
    ("container", "FORMAT", 80, "center"),
    ("codec", "CODEC", 80, "center"),
    ("fps", "IPS", 60, "center"),
    ("audio", "AUDIO", 170, "center"),
    ("size", "TAILLE", 100, "e"),
)
JOB_COLUMNS = (
    ("item", "VIDÉO / FORMAT", 360, "w"),
    ("progress", "PROGRESSION", 190, "w"),
    ("size", "TAILLE", 150, "center"),
    ("speed", "VITESSE", 100, "center"),
    ("eta", "RESTANT", 80, "center"),
    ("state", "ÉTAT", 190, "w"),
)

STATE_QUEUED = "En attente"
STATE_RUNNING = "Téléchargement"
STATE_FINALIZING = "Finalisation"
STATE_CANCELLING = "Annulation…"
STATE_DONE = "Terminé"
STATE_FAILED = "Échec"
STATE_CANCELLED = "Annulé"
ACTIVE_STATES = (STATE_QUEUED, STATE_RUNNING, STATE_FINALIZING, STATE_CANCELLING)
FINISHED_STATES = (STATE_DONE, STATE_FAILED, STATE_CANCELLED)


class DownloadCancelled(Exception):
    """Levée depuis le hook de progression pour interrompre yt-dlp."""


# --------------------------------------------------------------------------- #
# Logique indépendante de l'interface
# --------------------------------------------------------------------------- #


def get_config_path() -> Path:
    config_root = Path(os.environ.get("APPDATA", Path.home()))
    return config_root / APP_NAME / "config.json"


def get_default_download_dir() -> Path:
    return Path.home() / "Downloads"


def load_config(path: Path) -> dict[str, Any]:
    """Lit les préférences. Lève OSError / ValueError si le fichier est illisible."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("format inattendu")
    return data


def save_config(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def restore_geometry(value: Any, screen_w: int, screen_h: int) -> str | None:
    """Valide une géométrie enregistrée et la ramène dans l'écran actuel."""
    match = re.fullmatch(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", str(value or ""))
    if not match:
        return None
    width, height, x, y = map(int, match.groups())
    if width < 400 or height < 300 or width > screen_w or height > screen_h:
        return None
    x = min(max(0, x), screen_w - width)
    y = min(max(0, y), screen_h - height)
    return f"{width}x{height}+{x}+{y}"


def plural(count: int, singular: str, plural_form: str | None = None) -> str:
    word = singular if count <= 1 else (plural_form or singular + "s")
    return f"{count} {word}"


def format_size(size: int | float | None) -> str:
    if not size:
        return "Inconnue"
    value = float(size)
    for unit in ("o", "Ko", "Mo", "Go", "To"):
        if value < 1024 or unit == "To":
            return f"{value:.1f} {unit}"
        value /= 1024
    return "Inconnue"


def format_duration(seconds: int | float | None) -> str:
    if not seconds:
        return ""
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def progress_bar(percent: float, width: int = 10) -> str:
    filled = round(max(0.0, min(100.0, percent)) * width / 100)
    return "▰" * filled + "▱" * (width - filled)


def parse_version(version: str | None) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version or ""))


def is_newer_version(latest: str | None, current: str) -> bool:
    return bool(latest) and parse_version(latest) > parse_version(current)


def fetch_latest_ytdlp_version(timeout: float = 6) -> str | None:
    request = urllib.request.Request(PYPI_URL, headers={"User-Agent": APP_NAME})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.load(response)
    return data.get("info", {}).get("version")


def codec_name(vcodec: str | None) -> str:
    if not vcodec:
        return "?"
    lowered = vcodec.lower()
    if lowered.startswith(("avc1", "h264")):
        return "H.264"
    if lowered.startswith(("vp09", "vp9")):
        return "VP9"
    if lowered.startswith("av01"):
        return "AV1"
    if lowered.startswith(("hev1", "hvc1", "h265")):
        return "H.265"
    return vcodec.split(".")[0].upper()


def find_js_runtimes() -> dict[str, dict[str, str]]:
    """Moteurs JavaScript installés : YouTube en a besoin pour lister tous les formats."""
    found = {}
    for name in JS_RUNTIMES:
        path = shutil.which(name)
        if path:
            found[name] = {"path": path}
    return found


def make_youtube_options(
    browser_label: str, js_runtimes: dict[str, dict[str, str]] | None = None
) -> dict[str, Any]:
    options: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }
    if js_runtimes:
        options["js_runtimes"] = js_runtimes
    browser = BROWSERS.get(browser_label)
    if browser:
        options["cookiesfrombrowser"] = (browser,)
    return options


def _is_video(item: dict[str, Any]) -> bool:
    return item.get("vcodec") not in (None, "none", "images") and item.get("ext") != "mhtml"


def _is_audio_only(item: dict[str, Any]) -> bool:
    return item.get("vcodec") in (None, "none") and item.get("acodec") not in (None, "none")


def _has_audio(item: dict[str, Any]) -> bool:
    return item.get("acodec") not in (None, "none")


def _size(item: dict[str, Any] | None) -> float:
    if not item:
        return 0
    return item.get("filesize") or item.get("filesize_approx") or 0


def _best_audio(formats: list[dict[str, Any]], ext: str | None = None) -> dict[str, Any] | None:
    candidates = [
        f
        for f in formats
        if _is_audio_only(f)
        and (ext is None or f.get("ext") == ext)
        and "drc" not in str(f.get("format_id", ""))
    ]
    return max(candidates, key=lambda f: f.get("abr") or f.get("tbr") or 0, default=None)


def _auto_rank(item: dict[str, Any]) -> tuple:
    return (
        item.get("height") or 0,
        item.get("fps") or 0,
        AUTO_CODEC_RANK.get(codec_name(item.get("vcodec")), -1),
        item.get("tbr") or 0,
    )


def predict_auto_pick(
    formats: list[dict[str, Any]], has_ffmpeg: bool
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Devine les flux que yt-dlp retiendra pour la ligne « Meilleure qualité »."""
    videos = [f for f in formats if _is_video(f)]
    if has_ffmpeg:
        # Sélecteur : bv*[ext=mp4]+ba[ext=m4a] / bv*+ba / b
        mp4 = [f for f in videos if f.get("ext") == "mp4"]
        video = max(mp4 or videos, key=_auto_rank, default=None)
        audio = (_best_audio(formats, "m4a") if mp4 else None) or _best_audio(formats)
        return video, audio
    # Sélecteur : b[ext=mp4] / b  (flux déjà muxés uniquement)
    muxed = [f for f in videos if _has_audio(f)]
    mp4 = [f for f in muxed if f.get("ext") == "mp4"]
    return max(mp4 or muxed, key=_auto_rank, default=None), None


def _auto_choice(formats: list[dict[str, Any]], has_ffmpeg: bool) -> dict[str, Any] | None:
    video, audio = predict_auto_pick(formats, has_ffmpeg)
    if video is None:
        return None
    width, height, fps = video.get("width"), video.get("height"), video.get("fps")
    size = _size(video) + _size(audio) if _size(video) else 0
    if has_ffmpeg:
        selector = "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b"
        container = "MP4" if video.get("ext") == "mp4" else "MP4/MKV"
        audio_label = "Ajouté automatiquement"
    else:
        selector = "b[ext=mp4]/b"
        container = (video.get("ext") or "?").upper()
        audio_label = "Inclus"
    return {
        "quality": f"★  Meilleure qualité ({height}p)" if height else "★  Meilleure qualité",
        "resolution": f"{width}×{height}" if width and height else "auto",
        "container": container,
        "codec": codec_name(video.get("vcodec")),
        "fps": f"{fps:g}" if isinstance(fps, (int, float)) else "—",
        "audio": audio_label,
        "size": f"≈ {format_size(size)}" if size else "—",
        "selector": selector,
        "merge": "mp4/mkv",
        "kind": "auto",
        "format_id": video.get("format_id"),
    }


def build_choices(
    formats: list[dict[str, Any]], has_ffmpeg: bool, show_all: bool = False
) -> list[dict[str, Any]]:
    """Transforme la liste brute de yt-dlp en choix lisibles."""
    videos = [f for f in formats if _is_video(f)]
    if not show_all:
        direct = [f for f in videos if not str(f.get("protocol", "")).startswith("m3u8")]
        videos = direct or videos
        best_by_height: dict[int, dict[str, Any]] = {}
        for item in videos:
            height = item.get("height") or 0
            current = best_by_height.get(height)
            key = (
                -CODEC_PRIORITY.get(codec_name(item.get("vcodec")), 9),
                _has_audio(item),
                item.get("tbr") or 0,
            )
            if current is None or key > current[0]:
                best_by_height[height] = (key, item)  # type: ignore[assignment]
        videos = [entry[1] for entry in best_by_height.values()]  # type: ignore[index]

    videos.sort(
        key=lambda f: (
            f.get("height") or 0,
            f.get("fps") or 0,
            -CODEC_PRIORITY.get(codec_name(f.get("vcodec")), 9),
            f.get("tbr") or 0,
        ),
        reverse=True,
    )

    audio_m4a = _best_audio(formats, "m4a")
    audio_any = _best_audio(formats)
    choices: list[dict[str, Any]] = []

    auto = _auto_choice(formats, has_ffmpeg)
    if auto:
        choices.append(auto)

    for item in videos:
        has_audio = _has_audio(item)
        ext = item.get("ext") or "?"
        width, height = item.get("width"), item.get("height")
        fps = item.get("fps")
        size = _size(item)
        if has_audio:
            selector, merge, audio = item["format_id"], None, "Inclus"
        else:
            audio_ext = "m4a" if ext == "mp4" else "webm"
            partner = _best_audio(formats, audio_ext) or audio_any
            size = size + _size(partner) if size else 0
            selector = f"{item['format_id']}+ba[ext={audio_ext}]/{item['format_id']}+ba"
            merge = f"{ext}/mkv"
            audio = "Ajouté automatiquement" if has_ffmpeg else "⚠ FFmpeg requis"
        choices.append(
            {
                "quality": f"{height}p" if height else (item.get("format_note") or "Vidéo"),
                "resolution": f"{width}×{height}" if width and height else "—",
                "container": ext.upper(),
                "codec": codec_name(item.get("vcodec")),
                "fps": f"{fps:g}" if isinstance(fps, (int, float)) else "—",
                "audio": audio,
                "size": format_size(size) if size else "—",
                "selector": selector,
                "merge": merge,
                "kind": "video",
                "needs_ffmpeg": not has_audio,
                "format_id": item["format_id"],
            }
        )

    audio_pick = audio_m4a or audio_any
    if audio_pick:
        abr = audio_pick.get("abr")
        choices.append(
            {
                "quality": "♪  Audio seulement",
                "resolution": f"{abr:.0f} kb/s" if isinstance(abr, (int, float)) else "—",
                "container": (audio_pick.get("ext") or "?").upper(),
                "codec": (audio_pick.get("acodec") or "?").split(".")[0].upper(),
                "fps": "",
                "audio": "Piste audio",
                "size": format_size(_size(audio_pick)) if _size(audio_pick) else "—",
                "selector": "ba[ext=m4a]/ba",
                "merge": None,
                "kind": "audio",
            }
        )
    return choices


def explain_download_error(error: Exception | str) -> str:
    lowered = str(error).lower()
    if "ffmpeg" in lowered:
        return (
            "FFmpeg est nécessaire pour assembler la vidéo et l’audio. "
            "Installez-le (winget install Gyan.FFmpeg) ou choisissez un format avec audio inclus."
        )
    if "403" in lowered or "forbidden" in lowered:
        return (
            "YouTube a refusé le flux (HTTP 403). Actualisez les formats et réessayez. "
            f"Si la vidéo est accessible dans votre navigateur, choisissez-le dans « {COOKIES_LABEL} », "
            "fermez-le, puis cliquez sur « Réessayer ». Si l’erreur persiste, mettez yt-dlp à jour "
            "(bouton en haut à droite)."
        )
    if "unavailable" in lowered or "private video" in lowered:
        return (
            "Cette vidéo est indisponible. Elle peut être privée, supprimée, "
            "restreinte dans votre région ou nécessiter une connexion."
        )
    if "could not copy" in lowered and "cookie" in lowered:
        return f"Fermez complètement le navigateur choisi dans « {COOKIES_LABEL} », puis réessayez."
    return f"Échec : {error}"


def short_error_label(error: Exception | str) -> str:
    lowered = str(error).lower()
    if "ffmpeg" in lowered:
        return "Échec · FFmpeg manquant"
    if "403" in lowered or "forbidden" in lowered:
        return "Échec · accès refusé (403)"
    if "unavailable" in lowered or "private video" in lowered:
        return "Échec · vidéo indisponible"
    if "cookie" in lowered:
        return "Échec · cookies illisibles"
    return STATE_FAILED


def remove_files(paths: Iterable[str]) -> None:
    for path in paths:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            pass


def open_folder(path: Path) -> None:
    if sys.platform == "win32":
        os.startfile(path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def download_output_template(directory: Path, choice: dict[str, Any]) -> str:
    filename = "%(title)s [%(format_id)s].%(ext)s"
    if choice["kind"] != "audio":
        filename = "%(title)s [%(height)sp] [%(format_id)s].%(ext)s"
    return str(directory / filename)


def enable_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass


# --------------------------------------------------------------------------- #
# Interface
# --------------------------------------------------------------------------- #


class VideoDownloaderApp:
    def __init__(self, root: Tk) -> None:
        self.root = root
        self.root.title("Video Desk — Téléchargeur vidéo")
        self.scale = max(1.0, root.winfo_fpixels("1i") / 96)

        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.fetching = False
        self.updating = False
        self.latest_ytdlp: str | None = None
        self.raw_formats: list[dict[str, Any]] = []
        self.choices: list[dict[str, Any]] = []
        self.current_url = ""
        self.next_job_id = 1
        self.jobs: dict[int, dict[str, Any]] = {}
        self.download_slots = threading.BoundedSemaphore(MAX_CONCURRENT_DOWNLOADS)
        self.has_ffmpeg = shutil.which("ffmpeg") is not None
        self.js_runtimes = find_js_runtimes()
        self.config_path = get_config_path()
        self.config = self._load_config()
        self.download_dir = Path(self.config.get("download_dir") or get_default_download_dir()).expanduser()
        self.last_output_dir: Path | None = None

        browser = self.config.get("browser")
        self.url_var = StringVar()
        self.directory_var = StringVar(value=str(self.download_dir))
        self.browser_var = StringVar(value=browser if browser in BROWSERS else "Aucune")
        self.show_all_var = BooleanVar(value=bool(self.config.get("show_all", False)))
        self.title_var = StringVar(value="Aucune vidéo analysée")
        self.meta_var = StringVar(value="Collez un lien puis cliquez sur « Analyser » (ou Entrée).")
        self.status_var = StringVar(value="Prêt.")
        self.progress_var = StringVar(value=SELECTION_HINT)
        self.jobs_count_var = StringVar(value="Aucun téléchargement")
        self.job_detail_var = StringVar(value="")
        self.version_var = StringVar(value=f"yt-dlp {YTDLP_VERSION} · vérification des mises à jour…")

        self._place_window()
        self._configure_theme()
        self._build_ui()
        self._show_environment_hints()
        self._update_job_controls()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(100, self._process_events)
        self.check_updates()
        self.url_entry.focus_set()

    def _px(self, value: float) -> int:
        return int(value * self.scale)

    def _place_window(self) -> None:
        screen_w, screen_h = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        width = min(self._px(1280), screen_w - self._px(40))
        height = min(self._px(860), screen_h - self._px(60))
        self.root.minsize(min(self._px(900), width), min(self._px(640), height))
        geometry = restore_geometry(self.config.get("geometry"), screen_w, screen_h)
        if not geometry:
            top = max(0, (screen_h - height) // 2)
            geometry = f"{width}x{height}+{(screen_w - width) // 2}+{top}"
        self.root.geometry(geometry)
        if self.config.get("maximized") and sys.platform == "win32":
            self.root.state("zoomed")

    # ----------------------------------------------------------------- thème
    def _configure_theme(self) -> None:
        c = COLORS
        self.root.configure(bg=c["background"])
        self.root.option_add("*TCombobox*Listbox.background", c["surface"])
        self.root.option_add("*TCombobox*Listbox.foreground", c["text"])
        self.root.option_add("*TCombobox*Listbox.selectBackground", c["accent"])
        self.root.option_add("*TCombobox*Listbox.selectForeground", "#FFFFFF")
        self.root.option_add("*TCombobox*Listbox.font", ("Segoe UI", 10))

        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(".", background=c["background"], foreground=c["text"], font=("Segoe UI", 10))
        style.configure("App.TFrame", background=c["background"])
        style.configure("Card.TFrame", background=c["surface"])

        def label(name: str, bg: str, fg: str, font: tuple) -> None:
            style.configure(name, background=c[bg], foreground=c[fg], font=font)

        label("Section.TLabel", "surface", "text", ("Segoe UI Semibold", 11))
        label("Field.TLabel", "surface", "muted", ("Segoe UI", 9, "bold"))
        label("Hint.TLabel", "surface", "muted", ("Segoe UI", 9))
        label("Warn.TLabel", "surface", "danger", ("Segoe UI", 9))
        label("Status.TLabel", "surface", "text", ("Segoe UI Semibold", 10))
        label("Progress.TLabel", "surface", "muted", ("Segoe UI", 9))
        label("Brand.TLabel", "background", "text", ("Segoe UI Semibold", 14))
        label("HeaderHint.TLabel", "background", "muted", ("Segoe UI", 9))
        label("Count.TLabel", "surface", "accent", ("Segoe UI Semibold", 9))
        style.configure("BrandMark.TLabel", background=c["accent"], foreground="#FFFFFF", font=("Segoe UI Semibold", 11))

        style.configure(
            "TEntry",
            fieldbackground=c["background"],
            foreground=c["text"],
            insertcolor=c["accent"],
            bordercolor=c["border"],
            lightcolor=c["border"],
            darkcolor=c["border"],
            selectbackground=c["accent_dark"],
            selectforeground=c["accent"],
            padding=(10, 8),
        )
        style.map(
            "TEntry",
            bordercolor=[("focus", c["accent"])],
            lightcolor=[("focus", c["accent"])],
            darkcolor=[("focus", c["accent"])],
            fieldbackground=[("readonly", c["background"])],
            foreground=[("readonly", c["muted"])],
        )
        style.configure(
            "TButton",
            background=c["surface_light"],
            foreground=c["text"],
            bordercolor=c["border"],
            lightcolor=c["surface_light"],
            darkcolor=c["surface_light"],
            focuscolor=c["surface_light"],
            borderwidth=1,
            padding=(14, 8),
            font=("Segoe UI Semibold", 9),
        )
        style.map(
            "TButton",
            background=[("disabled", c["surface"]), ("active", c["border"])],
            foreground=[("disabled", c["muted"])],
        )
        style.configure("Small.TButton", padding=(10, 4))
        for name, padding, size in (("Accent.TButton", (18, 8), 10), ("SmallAccent.TButton", (10, 4), 9)):
            style.configure(
                name,
                background=c["accent"],
                foreground=c["background"],
                bordercolor=c["accent"],
                lightcolor=c["accent"],
                darkcolor=c["accent"],
                focuscolor=c["accent"],
                padding=padding,
                font=("Segoe UI Semibold", size),
            )
            style.map(
                name,
                background=[("disabled", c["surface_light"]), ("active", c["accent_hover"])],
                foreground=[("disabled", c["muted"])],
                bordercolor=[("disabled", c["border"])],
                lightcolor=[("disabled", c["surface_light"])],
                darkcolor=[("disabled", c["surface_light"])],
            )
        style.configure(
            "TCombobox",
            fieldbackground=c["background"],
            background=c["surface_light"],
            foreground=c["text"],
            arrowcolor=c["accent"],
            bordercolor=c["border"],
            lightcolor=c["border"],
            darkcolor=c["border"],
            padding=(8, 6),
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", c["background"])],
            foreground=[("readonly", c["text"])],
            selectbackground=[("readonly", c["background"])],
            selectforeground=[("readonly", c["text"])],
            bordercolor=[("focus", c["accent"])],
        )
        style.configure(
            "TCheckbutton",
            background=c["surface"],
            foreground=c["muted"],
            indicatorbackground=c["background"],
            indicatorforeground=c["accent"],
            font=("Segoe UI", 9),
        )
        style.map(
            "TCheckbutton",
            background=[("active", c["surface"])],
            indicatorbackground=[("selected", c["accent_dark"])],
        )
        style.configure(
            "Formats.Treeview",
            background=c["surface"],
            fieldbackground=c["surface"],
            foreground=c["text"],
            bordercolor=c["border"],
            lightcolor=c["border"],
            darkcolor=c["border"],
            borderwidth=1,
            rowheight=self._px(30),
            font=("Segoe UI", 10),
        )
        style.configure(
            "Formats.Treeview.Heading",
            background=c["surface_light"],
            foreground=c["muted"],
            bordercolor=c["surface_light"],
            lightcolor=c["surface_light"],
            darkcolor=c["surface_light"],
            relief="flat",
            padding=(10, 8),
            font=("Segoe UI Semibold", 8),
        )
        style.map("Formats.Treeview.Heading", background=[("active", c["surface_light"])])
        style.map(
            "Formats.Treeview",
            background=[("selected", c["accent_dark"])],
            foreground=[("selected", c["accent"])],
        )
        style.layout("Formats.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        style.configure(
            "Vertical.TScrollbar",
            background=c["surface_light"],
            troughcolor=c["surface"],
            bordercolor=c["surface"],
            lightcolor=c["surface_light"],
            darkcolor=c["surface_light"],
            arrowcolor=c["muted"],
            gripcount=0,
        )
        style.map("Vertical.TScrollbar", background=[("active", c["border"])])

    # ------------------------------------------------------------ préférences
    def _load_config(self) -> dict[str, Any]:
        try:
            return load_config(self.config_path)
        except (OSError, ValueError) as error:
            error_text = str(error)
            self.root.after(
                100,
                lambda: messagebox.showwarning(
                    "Préférences",
                    f"Impossible de lire les préférences : {error_text}",
                    parent=self.root,
                ),
            )
            return {}

    def _save_preferences(self, include_window: bool = False) -> bool:
        self.config.update(
            {
                "download_dir": str(self.download_dir),
                "browser": self.browser_var.get(),
                "show_all": self.show_all_var.get(),
            }
        )
        if include_window:
            maximized = self.root.state() == "zoomed"
            self.config["maximized"] = maximized
            if not maximized:
                self.config["geometry"] = self.root.winfo_geometry()
        try:
            save_config(self.config_path, self.config)
        except OSError as error:
            if not include_window:
                messagebox.showerror(
                    "Préférences", f"Impossible d’enregistrer les préférences :\n{error}", parent=self.root
                )
            return False
        return True

    # ---------------------------------------------------------------- layout
    def _build_ui(self) -> None:
        px = self._px
        container = ttk.Frame(self.root, padding=(px(20), px(10), px(20), px(14)), style="App.TFrame")
        container.pack(fill="both", expand=True)
        container.columnconfigure(0, weight=1)
        container.rowconfigure(2, weight=3, minsize=px(260))
        container.rowconfigure(3, weight=2, minsize=px(170))

        self._build_header(container)
        self._build_source_card(container)
        self._build_formats_card(container)
        self._build_jobs_card(container)

    def _build_header(self, parent: ttk.Frame) -> None:
        px = self._px
        header = ttk.Frame(parent, style="App.TFrame")
        header.grid(row=0, column=0, sticky="ew", pady=(0, px(8)))
        header.columnconfigure(2, weight=1)
        ttk.Label(header, text="▶", style="BrandMark.TLabel", padding=(px(7), px(3))).grid(row=0, column=0)
        ttk.Label(header, text="Video Desk", style="Brand.TLabel").grid(row=0, column=1, padx=(px(9), 0))
        ttk.Label(header, textvariable=self.version_var, style="HeaderHint.TLabel").grid(
            row=0, column=2, sticky="e", padx=(0, px(10))
        )
        self.update_button = ttk.Button(
            header, text="Vérifier", style="Small.TButton", command=self.on_update_click
        )
        self.update_button.grid(row=0, column=3, sticky="e")

    def _build_source_card(self, parent: ttk.Frame) -> None:
        px = self._px
        source = ttk.Frame(parent, padding=px(14), style="Card.TFrame")
        source.grid(row=1, column=0, sticky="ew")
        source.columnconfigure(0, weight=1)

        self.url_entry = ttk.Entry(source, textvariable=self.url_var, font=("Segoe UI", 10))
        self.url_entry.grid(row=0, column=0, sticky="ew", padx=(0, px(8)))
        self.url_entry.bind("<Return>", lambda _e: self.fetch_formats())
        self.fetch_button = ttk.Button(source, text="Analyser", style="Accent.TButton", command=self.fetch_formats)
        self.fetch_button.grid(row=0, column=1, sticky="ew")

        options_row = ttk.Frame(source, style="Card.TFrame")
        options_row.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(px(10), 0))
        options_row.columnconfigure(1, weight=1)
        ttk.Label(options_row, text="DOSSIER", style="Field.TLabel").grid(row=0, column=0, padx=(0, px(8)))
        self.directory_entry = ttk.Entry(options_row, textvariable=self.directory_var, state="readonly")
        self.directory_entry.grid(row=0, column=1, sticky="ew", padx=(0, px(8)))
        self.folder_button = ttk.Button(options_row, text="Parcourir…", command=self.choose_directory)
        self.folder_button.grid(row=0, column=2, padx=(0, px(20)))
        ttk.Label(options_row, text=COOKIES_LABEL.upper(), style="Field.TLabel").grid(
            row=0, column=3, padx=(0, px(8))
        )
        self.browser_select = ttk.Combobox(
            options_row, textvariable=self.browser_var, values=list(BROWSERS), state="readonly", width=9
        )
        self.browser_select.grid(row=0, column=4)
        self.browser_select.bind("<<ComboboxSelected>>", self._on_browser_selected)

    def _build_formats_card(self, parent: ttk.Frame) -> None:
        px = self._px
        card = ttk.Frame(parent, padding=px(14), style="Card.TFrame")
        card.grid(row=2, column=0, sticky="nsew", pady=(px(10), 0))
        card.columnconfigure(0, weight=1)
        card.rowconfigure(1, weight=1)

        top = ttk.Frame(card, style="Card.TFrame")
        top.grid(row=0, column=0, sticky="ew", pady=(0, px(10)))
        top.columnconfigure(0, weight=1)
        ttk.Label(top, textvariable=self.title_var, style="Section.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(top, textvariable=self.meta_var, style="Hint.TLabel").grid(row=1, column=0, sticky="w")
        ttk.Checkbutton(
            top,
            text="Afficher tous les formats",
            variable=self.show_all_var,
            command=self._on_show_all_toggled,
        ).grid(row=0, column=1, rowspan=2, sticky="e")

        list_frame = ttk.Frame(card, style="Card.TFrame")
        list_frame.grid(row=1, column=0, sticky="nsew")
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(0, weight=1)
        self.format_list = ttk.Treeview(
            list_frame,
            columns=[col[0] for col in COLUMNS],
            show="headings",
            selectmode="extended",
            style="Formats.Treeview",
            height=4,
        )
        for key, title, width, anchor in COLUMNS:
            self.format_list.heading(key, text=title, anchor=anchor)
            self.format_list.column(
                key, width=px(width), minwidth=px(50), anchor=anchor, stretch=key in ("quality", "audio")
            )
        self.format_list.tag_configure("odd", background=COLORS["row_alt"])
        self.format_list.tag_configure("special", foreground=COLORS["accent"])
        self.format_list.tag_configure("warn", foreground=COLORS["danger"])
        self.format_list.grid(row=0, column=0, sticky="nsew")
        self.format_list.bind("<<TreeviewSelect>>", lambda _e: self._update_buttons())
        self.format_list.bind("<Double-1>", lambda _e: self.download_selected())
        scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=self.format_list.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.format_list.configure(yscrollcommand=scrollbar.set)

        self.env_hint = ttk.Label(card, text="", style="Hint.TLabel", wraplength=px(900), justify="left")
        self.env_hint.grid(row=2, column=0, sticky="w", pady=(px(8), 0))

        # Barre d'action : juste sous la liste, là où l'on choisit.
        action = ttk.Frame(card, style="Card.TFrame")
        action.grid(row=3, column=0, sticky="ew", pady=(px(10), 0))
        action.columnconfigure(0, weight=1)
        ttk.Label(action, textvariable=self.status_var, style="Status.TLabel", wraplength=px(700), justify="left").grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(action, textvariable=self.progress_var, style="Progress.TLabel", wraplength=px(700)).grid(
            row=1, column=0, sticky="w"
        )
        self.download_button = ttk.Button(
            action,
            text="↓  Télécharger la sélection",
            style="Accent.TButton",
            command=self.download_selected,
            state="disabled",
        )
        self.download_button.grid(row=0, column=1, rowspan=2, sticky="e")

    def _build_jobs_card(self, parent: ttk.Frame) -> None:
        px = self._px
        card = ttk.Frame(parent, padding=px(14), style="Card.TFrame")
        card.grid(row=3, column=0, sticky="nsew", pady=(px(10), 0))
        card.columnconfigure(0, weight=1)
        card.rowconfigure(1, weight=1)

        header = ttk.Frame(card, style="Card.TFrame")
        header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, px(8)))
        header.columnconfigure(2, weight=1)
        ttk.Label(header, text="TÉLÉCHARGEMENTS", style="Field.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(header, textvariable=self.jobs_count_var, style="Count.TLabel").grid(
            row=0, column=1, sticky="w", padx=(px(12), 0)
        )
        toolbar = ttk.Frame(header, style="Card.TFrame")
        toolbar.grid(row=0, column=2, sticky="e")
        self.retry_button = ttk.Button(toolbar, text="↻  Réessayer", style="Small.TButton", command=self.retry_selected_jobs)
        self.cancel_button = ttk.Button(toolbar, text="✕  Annuler", style="Small.TButton", command=self.cancel_selected_jobs)
        self.remove_button = ttk.Button(toolbar, text="Retirer", style="Small.TButton", command=self.remove_selected_jobs)
        self.clear_button = ttk.Button(toolbar, text="Nettoyer la liste", style="Small.TButton", command=self.clear_finished_jobs)
        self.open_button = ttk.Button(toolbar, text="📁  Ouvrir le dossier", style="Small.TButton", command=self.open_output_folder)
        for button in (self.retry_button, self.cancel_button, self.remove_button, self.clear_button, self.open_button):
            button.pack(side="left", padx=(px(6), 0))

        self.jobs_list = ttk.Treeview(
            card,
            columns=[col[0] for col in JOB_COLUMNS],
            show="headings",
            selectmode="extended",
            style="Formats.Treeview",
            height=3,
        )
        for key, title, width, anchor in JOB_COLUMNS:
            self.jobs_list.heading(key, text=title, anchor=anchor)
            self.jobs_list.column(key, width=px(width), minwidth=px(70), anchor=anchor, stretch=key == "item")
        self.jobs_list.tag_configure("failed", foreground=COLORS["danger"])
        self.jobs_list.tag_configure("done", foreground=COLORS["success"])
        self.jobs_list.tag_configure("cancelled", foreground=COLORS["muted"])
        self.jobs_list.grid(row=1, column=0, sticky="nsew")
        self.jobs_list.bind("<<TreeviewSelect>>", lambda _e: self._update_job_controls())
        self.jobs_list.bind("<Double-1>", lambda _e: self.open_output_folder())
        self.jobs_list.bind("<Button-3>", self._show_job_menu)
        self.jobs_list.bind("<Delete>", lambda _e: self.remove_selected_jobs())
        jobs_scrollbar = ttk.Scrollbar(card, orient="vertical", command=self.jobs_list.yview)
        jobs_scrollbar.grid(row=1, column=1, sticky="ns")
        self.jobs_list.configure(yscrollcommand=jobs_scrollbar.set)

        self.job_detail = ttk.Label(
            card, textvariable=self.job_detail_var, style="Hint.TLabel", wraplength=px(1000), justify="left"
        )
        self.job_detail.grid(row=2, column=0, columnspan=2, sticky="w", pady=(px(8), 0))

        self.job_menu = Menu(self.root, tearoff=False)
        self.job_menu.add_command(label="Réessayer", command=self.retry_selected_jobs)
        self.job_menu.add_command(label="Annuler", command=self.cancel_selected_jobs)
        self.job_menu.add_command(label="Retirer de la liste", command=self.remove_selected_jobs)
        self.job_menu.add_separator()
        self.job_menu.add_command(label="Ouvrir le dossier", command=self.open_output_folder)

    def _show_environment_hints(self) -> None:
        hints = []
        style = "Warn.TLabel"
        if not self.js_runtimes:
            hints.append(
                "⚠ Aucun moteur JavaScript (Node.js ou Deno) détecté : YouTube ne proposera que "
                "très peu de formats. Installez Node.js (winget install OpenJS.NodeJS) puis relancez."
            )
        if not self.has_ffmpeg:
            hints.append(
                "⚠ FFmpeg absent : les qualités supérieures à 360p ne pourront pas être assemblées "
                "avec l’audio (winget install Gyan.FFmpeg)."
            )
        if hints:
            self.env_hint.configure(text="\n".join(hints), style=style)
        else:
            self.env_hint.grid_remove()

    # ------------------------------------------------------------- actions
    def _youtube_options(self) -> dict[str, Any]:
        return make_youtube_options(self.browser_var.get(), self.js_runtimes)

    def _on_browser_selected(self, _event: Any = None) -> None:
        self.browser_select.selection_clear()
        self._save_preferences()

    def _on_show_all_toggled(self) -> None:
        self._refresh_choices()
        self._save_preferences()

    def _update_buttons(self) -> None:
        self.fetch_button.configure(state="disabled" if self.fetching else "normal")
        can_download = not self.fetching and bool(self.format_list.selection())
        self.download_button.configure(state="normal" if can_download else "disabled")

    def _set_fetching(self, fetching: bool) -> None:
        self.fetching = fetching
        self.root.configure(cursor="watch" if fetching else "")
        self._update_buttons()

    def fetch_formats(self) -> None:
        if self.fetching:
            return
        url = self.url_var.get().strip()
        if not url:
            messagebox.showerror("Lien manquant", "Collez le lien de la vidéo.", parent=self.root)
            return
        self._set_fetching(True)
        self.status_var.set("Analyse de la vidéo…")
        self.progress_var.set(SELECTION_HINT)
        self.title_var.set("Analyse en cours…")
        self.meta_var.set(url)
        self.format_list.delete(*self.format_list.get_children())
        self.raw_formats = []
        self.choices = []
        self.current_url = ""
        threading.Thread(target=self._fetch_worker, args=(url, self._youtube_options()), daemon=True).start()

    def _fetch_worker(self, url: str, options: dict[str, Any]) -> None:
        try:
            with yt_dlp.YoutubeDL(options) as downloader:
                info = downloader.extract_info(url, download=False)
            self.events.put(("formats", (url, info)))
        except Exception as error:  # noqa: BLE001 - message affiché à l'utilisateur
            self.events.put(("fetch_error", str(error)))

    def _refresh_choices(self) -> None:
        self.choices = build_choices(self.raw_formats, self.has_ffmpeg, self.show_all_var.get())
        self.format_list.delete(*self.format_list.get_children())
        for index, choice in enumerate(self.choices):
            tags = ["odd"] if index % 2 else []
            if choice["kind"] != "video":
                tags.append("special")
            elif choice.get("needs_ffmpeg") and not self.has_ffmpeg:
                tags.append("warn")
            values = [f"  {choice[key]}" if key == "quality" else choice[key] for key, *_ in COLUMNS]
            self.format_list.insert("", "end", iid=str(index), values=values, tags=tags)
        if self.choices:
            self.format_list.selection_set("0")
            self.format_list.focus("0")
            self.format_list.yview_moveto(0)
        self._update_buttons()

    def choose_directory(self) -> None:
        selected = filedialog.askdirectory(
            title="Choisir le dossier de téléchargement",
            initialdir=self.directory_var.get(),
            mustexist=True,
            parent=self.root,
        )
        if not selected:
            return
        previous = self.download_dir
        self.download_dir = Path(selected)
        if not self._save_preferences():
            self.download_dir = previous
            return
        self.directory_var.set(str(self.download_dir))

    def open_output_folder(self) -> None:
        jobs = self._selected_jobs()
        target = jobs[0][1]["directory"] if jobs else (self.last_output_dir or self.download_dir)
        try:
            target.mkdir(parents=True, exist_ok=True)
            open_folder(target)
        except OSError as error:
            messagebox.showerror("Dossier", f"Impossible d’ouvrir le dossier :\n{error}", parent=self.root)

    # ------------------------------------------------------ téléchargements
    def download_selected(self) -> None:
        if self.fetching:
            return
        selected = self.format_list.selection()
        if not selected:
            messagebox.showinfo("Format requis", "Sélectionnez une qualité.", parent=self.root)
            return
        choices = [self.choices[int(item)] for item in selected]
        if any(choice.get("needs_ffmpeg") for choice in choices) and not self.has_ffmpeg:
            proceed = messagebox.askyesno(
                "FFmpeg requis",
                "Au moins un de ces formats ne contient pas d’audio et FFmpeg n’est pas installé : "
                "la vidéo et l’audio seront enregistrés séparément.\n\nContinuer ?",
                parent=self.root,
            )
            if not proceed:
                return
        for choice in choices:
            job_id = self.next_job_id
            self.next_job_id += 1
            self.jobs[job_id] = {
                "label": f"{self.title_var.get()} — {choice['quality'].strip('★♪ ')}",
                "url": self.current_url,
                "choice": choice,
                "directory": self.download_dir,
                "attempt": 0,
            }
            self.jobs_list.insert("", "end", iid=str(job_id), values=("",) * len(JOB_COLUMNS))
            self._start_job(job_id)
        self.jobs_list.see(str(self.next_job_id - 1))
        self.status_var.set(
            f"{plural(len(choices), 'téléchargement ajouté', 'téléchargements ajoutés')} à la file."
        )

    def _start_job(self, job_id: int) -> None:
        job = self.jobs[job_id]
        job["attempt"] += 1
        job["cancel"] = threading.Event()
        job.update(state=STATE_QUEUED, detail="", percent=0.0, downloaded=0, total=None, speed=None, eta=None)
        self._render_job(job_id)
        threading.Thread(
            target=self._download_worker,
            args=(
                job_id,
                job["attempt"],
                job["url"],
                job["choice"],
                job["directory"],
                self._youtube_options(),
                job["cancel"],
            ),
            daemon=True,
        ).start()

    def _download_worker(
        self,
        job_id: int,
        attempt: int,
        url: str,
        choice: dict[str, Any],
        directory: Path,
        options: dict[str, Any],
        cancel: threading.Event,
    ) -> None:
        def emit(event: str, *data: Any) -> None:
            self.events.put((event, (job_id, attempt, *data)))

        with self.download_slots:
            if cancel.is_set():
                emit("job_cancelled")
                return
            emit("job_started")
            written: set[str] = set()

            def progress_hook(data: dict[str, Any]) -> None:
                if cancel.is_set():
                    raise DownloadCancelled()
                # On ne note que les fichiers créés par cette tâche, pour ne jamais
                # effacer une vidéo déjà présente lors d'une annulation.
                filename = data.get("filename")
                if data.get("status") == "downloading" and data.get("tmpfilename"):
                    written.add(data["tmpfilename"])
                elif data.get("status") == "finished" and filename and f"{filename}.part" in written:
                    written.add(filename)
                if data.get("status") == "downloading":
                    emit(
                        "job_progress",
                        data.get("downloaded_bytes") or 0,
                        data.get("total_bytes") or data.get("total_bytes_estimate"),
                        data.get("speed"),
                        data.get("eta"),
                    )
                elif data.get("status") == "finished":
                    emit("job_finalizing")

            try:
                directory.mkdir(parents=True, exist_ok=True)
                options = {
                    **options,
                    "format": choice["selector"],
                    "outtmpl": download_output_template(directory, choice),
                    "progress_hooks": [progress_hook],
                    "windowsfilenames": True,
                }
                if choice.get("merge") and self.has_ffmpeg:
                    options["merge_output_format"] = choice["merge"]
                with yt_dlp.YoutubeDL(options) as downloader:
                    downloader.download([url])
            except Exception as error:  # noqa: BLE001
                if cancel.is_set():
                    remove_files(written)
                    emit("job_cancelled")
                else:
                    emit("job_error", str(error))
            else:
                emit("job_done", directory)

    def _render_job(self, job_id: int) -> None:
        job = self.jobs.get(job_id)
        if not job or not self.jobs_list.exists(str(job_id)):
            return
        state = job["state"]
        percent = job.get("percent") or 0.0
        if state == STATE_DONE:
            progress = f"{progress_bar(100)}  100 %"
        elif state in (STATE_QUEUED, STATE_FAILED, STATE_CANCELLED):
            progress = ""
        else:
            progress = f"{progress_bar(percent)}  {percent:.0f} %"
        size = ""
        if job.get("total"):
            size = f"{format_size(job['downloaded'])} / {format_size(job['total'])}"
        running = state == STATE_RUNNING
        speed = f"{format_size(job['speed'])}/s" if running and job.get("speed") else ""
        eta = (format_duration(job["eta"]) or "0:00") if running and job.get("eta") is not None else ""
        label = job.get("short_state") if state == STATE_FAILED else state
        tags = {
            STATE_FAILED: ("failed",),
            STATE_DONE: ("done",),
            STATE_CANCELLED: ("cancelled",),
        }.get(state, ())
        self.jobs_list.item(
            str(job_id), values=(job["label"], progress, size, speed, eta, label), tags=tags
        )

    def _job_changed(self, job_id: int) -> None:
        self._render_job(job_id)
        self._refresh_job_summary()
        self._update_job_controls()

    def _refresh_job_summary(self) -> None:
        states = [job["state"] for job in self.jobs.values()]
        if not states:
            self.jobs_count_var.set("Aucun téléchargement")
            return
        running = sum(s in (STATE_RUNNING, STATE_FINALIZING, STATE_CANCELLING) for s in states)
        parts = [
            plural(running, "en cours", "en cours") if running else "",
            plural(states.count(STATE_QUEUED), "en attente", "en attente") if STATE_QUEUED in states else "",
            plural(states.count(STATE_DONE), "terminé") if STATE_DONE in states else "",
            plural(states.count(STATE_FAILED), "échec") if STATE_FAILED in states else "",
            plural(states.count(STATE_CANCELLED), "annulé") if STATE_CANCELLED in states else "",
        ]
        summary = "  ·  ".join(part for part in parts if part)
        if running or STATE_QUEUED in states:
            summary += f"   ({MAX_CONCURRENT_DOWNLOADS} simultanés maximum)"
        self.jobs_count_var.set(summary)

    def _selected_jobs(self) -> list[tuple[int, dict[str, Any]]]:
        selected = []
        for iid in self.jobs_list.selection():
            job = self.jobs.get(int(iid))
            if job:
                selected.append((int(iid), job))
        return selected

    def _update_job_controls(self) -> None:
        selected = self._selected_jobs()
        states = {job["state"] for _, job in selected}
        can_retry = bool(states & {STATE_FAILED, STATE_CANCELLED})
        can_cancel = bool(states & {STATE_QUEUED, STATE_RUNNING})
        can_remove = bool(states & set(FINISHED_STATES))
        can_clear = any(job["state"] in FINISHED_STATES for job in self.jobs.values())
        for button, enabled in (
            (self.retry_button, can_retry),
            (self.cancel_button, can_cancel),
            (self.remove_button, can_remove),
            (self.clear_button, can_clear),
        ):
            button.configure(state="normal" if enabled else "disabled")
        for index, enabled in ((0, can_retry), (1, can_cancel), (2, can_remove)):
            self.job_menu.entryconfigure(index, state="normal" if enabled else "disabled")

        if len(selected) == 1 and selected[0][1].get("detail"):
            job = selected[0][1]
            style = "Warn.TLabel" if job["state"] == STATE_FAILED else "Hint.TLabel"
            self.job_detail.configure(style=style)
            self.job_detail_var.set(job["detail"])
            self.job_detail.grid()
        else:
            self.job_detail_var.set("")
            self.job_detail.grid_remove()

    def _show_job_menu(self, event: Any) -> None:
        row = self.jobs_list.identify_row(event.y)
        if not row:
            return
        if row not in self.jobs_list.selection():
            self.jobs_list.selection_set(row)
        self._update_job_controls()
        self.job_menu.tk_popup(event.x_root, event.y_root)

    def retry_selected_jobs(self) -> None:
        for job_id, job in self._selected_jobs():
            if job["state"] in (STATE_FAILED, STATE_CANCELLED):
                self._start_job(job_id)
        self._refresh_job_summary()
        self._update_job_controls()

    def cancel_selected_jobs(self) -> None:
        for job_id, job in self._selected_jobs():
            if job["state"] == STATE_QUEUED:
                job["cancel"].set()
                job["state"] = STATE_CANCELLED
            elif job["state"] == STATE_RUNNING:
                job["cancel"].set()
                job["state"] = STATE_CANCELLING
            else:
                continue
            self._job_changed(job_id)

    def remove_selected_jobs(self) -> None:
        for job_id, job in self._selected_jobs():
            if job["state"] in FINISHED_STATES:
                del self.jobs[job_id]
                self.jobs_list.delete(str(job_id))
        self._refresh_job_summary()
        self._update_job_controls()

    def clear_finished_jobs(self) -> None:
        for job_id in [jid for jid, job in self.jobs.items() if job["state"] in FINISHED_STATES]:
            del self.jobs[job_id]
            self.jobs_list.delete(str(job_id))
        self._refresh_job_summary()
        self._update_job_controls()

    def _active_job_count(self) -> int:
        return sum(job["state"] in ACTIVE_STATES for job in self.jobs.values())

    # -------------------------------------------------------- mise à jour
    def check_updates(self) -> None:
        self.version_var.set(f"yt-dlp {YTDLP_VERSION} · vérification des mises à jour…")
        self.update_button.configure(state="disabled")

        def worker() -> None:
            try:
                latest = fetch_latest_ytdlp_version()
            except Exception:  # noqa: BLE001 - hors ligne, proxy…
                latest = None
            self.events.put(("ytdlp_latest", latest))

        threading.Thread(target=worker, daemon=True).start()

    def _show_update_state(self) -> None:
        latest = self.latest_ytdlp
        if is_newer_version(latest, YTDLP_VERSION):
            self.version_var.set(f"yt-dlp {YTDLP_VERSION} · version {latest} disponible")
            self.update_button.configure(text="Mettre à jour yt-dlp", style="SmallAccent.TButton", state="normal")
        elif latest:
            self.version_var.set(f"yt-dlp {YTDLP_VERSION} · à jour")
            self.update_button.configure(text="Vérifier", style="Small.TButton", state="normal")
        else:
            self.version_var.set(f"yt-dlp {YTDLP_VERSION} · vérification impossible (hors ligne ?)")
            self.update_button.configure(text="Vérifier", style="Small.TButton", state="normal")

    def on_update_click(self) -> None:
        if is_newer_version(self.latest_ytdlp, YTDLP_VERSION):
            self.update_ytdlp()
        else:
            self.check_updates()

    def update_ytdlp(self) -> None:
        if self.updating:
            return
        if getattr(sys, "frozen", False):
            messagebox.showinfo(
                "Mise à jour de yt-dlp",
                f"Cet exécutable embarque yt-dlp {YTDLP_VERSION}.\n\n"
                "Pour passer à la version "
                f"{self.latest_ytdlp}, relancez build_windows.bat afin de regénérer l’exécutable.",
                parent=self.root,
            )
            return
        if self._active_job_count():
            messagebox.showwarning(
                "Mise à jour de yt-dlp",
                "Attendez la fin des téléchargements en cours avant de mettre yt-dlp à jour.",
                parent=self.root,
            )
            return
        if not messagebox.askyesno(
            "Mise à jour de yt-dlp",
            f"Installer yt-dlp {self.latest_ytdlp} (version actuelle : {YTDLP_VERSION}) avec pip ?\n\n"
            "L’application devra ensuite être redémarrée.",
            parent=self.root,
        ):
            return
        self.updating = True
        self.version_var.set(f"Mise à jour de yt-dlp vers {self.latest_ytdlp}…")
        self.update_button.configure(state="disabled")

        def worker() -> None:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                result = subprocess.run(
                    [sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp[default]"],
                    capture_output=True,
                    text=True,
                    creationflags=flags,
                    timeout=600,
                )
                ok, output = result.returncode == 0, (result.stderr or result.stdout)
            except (OSError, subprocess.SubprocessError) as error:
                ok, output = False, str(error)
            self.events.put(("ytdlp_updated", (ok, output)))

        threading.Thread(target=worker, daemon=True).start()

    def _on_ytdlp_updated(self, ok: bool, output: str) -> None:
        self.updating = False
        if not ok:
            self._show_update_state()
            details = "\n".join(output.strip().splitlines()[-6:])
            messagebox.showerror("Mise à jour de yt-dlp", f"La mise à jour a échoué :\n\n{details}", parent=self.root)
            return
        self.version_var.set(f"yt-dlp {self.latest_ytdlp} installé · redémarrage nécessaire")
        self.update_button.configure(text="Redémarrer", style="SmallAccent.TButton", state="normal",
                                     command=self.restart)
        if messagebox.askyesno(
            "Mise à jour de yt-dlp", "yt-dlp a été mis à jour. Redémarrer l’application maintenant ?", parent=self.root
        ):
            self.restart()

    def restart(self) -> None:
        if self._active_job_count() and not messagebox.askyesno(
            "Redémarrer", "Des téléchargements sont en cours et seront interrompus. Redémarrer quand même ?",
            parent=self.root,
        ):
            return
        self._save_preferences(include_window=True)
        subprocess.Popen([sys.executable, os.path.abspath(sys.argv[0]), *sys.argv[1:]])
        self.root.destroy()

    def on_close(self) -> None:
        active = self._active_job_count()
        if active and not messagebox.askyesno(
            "Quitter",
            f"{plural(active, 'téléchargement')} en cours ou en attente "
            f"{'sera interrompu' if active == 1 else 'seront interrompus'}. Quitter quand même ?",
            parent=self.root,
        ):
            return
        self._save_preferences(include_window=True)
        self.root.destroy()

    # ------------------------------------------------------------ événements
    def _handle_job_event(self, event: str, payload: tuple) -> None:
        job_id, attempt, *data = payload
        job = self.jobs.get(job_id)
        if not job or job["attempt"] != attempt:
            return  # tâche retirée ou relancée depuis : événement périmé
        if event == "job_started":
            if job["state"] == STATE_QUEUED:
                job["state"] = STATE_RUNNING
        elif event == "job_progress":
            downloaded, total, speed, eta = data
            if job["state"] in (STATE_QUEUED, STATE_RUNNING, STATE_FINALIZING):
                job["state"] = STATE_RUNNING
            job.update(downloaded=downloaded, total=total, speed=speed, eta=eta)
            job["percent"] = downloaded * 100 / total if total else 0.0
        elif event == "job_finalizing":
            if job["state"] == STATE_RUNNING:
                job["state"] = STATE_FINALIZING
                job["percent"] = 100.0
        elif event == "job_done":
            job["state"] = STATE_DONE
            job["detail"] = f"Enregistré dans {data[0]}"
            self.last_output_dir = data[0]
        elif event == "job_cancelled":
            job["state"] = STATE_CANCELLED
            job["detail"] = "Téléchargement annulé, fichiers partiels supprimés."
        elif event == "job_error":
            error = data[0]
            job["state"] = STATE_FAILED
            job["short_state"] = short_error_label(error)
            first_line = str(error).splitlines()[0][:300] if error else ""
            explanation = explain_download_error(error)
            job["detail"] = explanation if first_line in explanation else f"{explanation}\nDétail : {first_line}"
        self._job_changed(job_id)

    def _process_events(self) -> None:
        while True:
            try:
                event, payload = self.events.get_nowait()
            except queue.Empty:
                break

            if event.startswith("job_"):
                self._handle_job_event(event, payload)
            elif event == "formats":
                url, info = payload
                self.current_url = url
                self.raw_formats = info.get("formats") or []
                self.title_var.set(info.get("title") or "Vidéo")
                meta = [
                    info.get("channel") or info.get("uploader") or "",
                    format_duration(info.get("duration")),
                    f"{info['view_count']:,} vues".replace(",", " ") if info.get("view_count") else "",
                ]
                self.meta_var.set("  ·  ".join(part for part in meta if part))
                self.progress_var.set(SELECTION_HINT)
                self._set_fetching(False)
                self._refresh_choices()
                count = sum(1 for c in self.choices if c["kind"] == "video")
                self.status_var.set(
                    f"{plural(count, 'qualité disponible', 'qualités disponibles')}. "
                    "Sélectionnez-en une puis téléchargez."
                    if self.choices
                    else "Aucun format téléchargeable trouvé."
                )
            elif event == "fetch_error":
                self.title_var.set("Analyse impossible")
                self.meta_var.set(f"Vérifiez le lien ou choisissez un navigateur dans « {COOKIES_LABEL} ».")
                self.status_var.set(explain_download_error(payload))
                self.progress_var.set(str(payload).splitlines()[0][:200] if payload else "")
                self._set_fetching(False)
            elif event == "ytdlp_latest":
                self.latest_ytdlp = payload
                if not self.updating:
                    self._show_update_state()
            elif event == "ytdlp_updated":
                self._on_ytdlp_updated(*payload)
        self.root.after(100, self._process_events)


def main() -> None:
    enable_dpi_awareness()
    root = Tk()
    VideoDownloaderApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
