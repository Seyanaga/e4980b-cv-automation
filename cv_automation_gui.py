"""E4980B C-V / G-V 自動掃引 + レポート生成 (v0.8.1)

Keysight E4980B を LAN (socket 5025) 経由で制御し、C-V / G-V を自動測定する。
- 周波数: 1MHz, 100kHz, 10kHz, 1kHz。各周波数で順方向・逆方向の計8スイープ。
- 掃引点数: 201点。測定は CPD (Cp, D) を取得し、G = 2πf·C·D (並列モデル) を計算。
- 結果: CSV (D列を含む) / C-V PNG / G-V PNG / PDFレポート / ログファイルを出力。
- 設定は config.json に保存され、次回起動時に復元される。
- 測定後もウィンドウは開いたままなので、そのまま次の測定を開始できる。
- モックモードでは実機に接続せず擬似データを生成する。

測定の SCPI シーケンスは元の CV_automation_GUI.py から変更していない
(legacy/CV_automation_GUI_original.py 参照)。変更点は CHANGELOG.md を参照。
"""

import csv
import hashlib
import json
import math
import os
import queue
import re
import socket
import subprocess
import sys
import textwrap
import threading
import time
import urllib.request
import webbrowser
from datetime import datetime

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except Exception:  # ヘッドレス環境 (CI等) でも import できるようにする
    tk = None
    filedialog = messagebox = ttk = None

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages

__version__ = "0.8.1"
CONFIG_SCHEMA_VERSION = 1

N_POINTS = 201
FREQ_LIST = [1e6, 1e5, 1e4, 1e3]  # 1MHz, 100k, 10k, 1k
EPS0 = 8.8541878128e-12  # F/m
# |D| がこれを超える点は Cp が信用できない (リーク支配) として警告する
D_WARN_THRESHOLD = 1.0

DEFAULT_CONFIG = {
    "schema_version": CONFIG_SCHEMA_VERSION,
    "ip": "192.168.1.101",
    "port": 5025,
    "device_name": "unknown_device",
    "vstart": -3.0,
    "vend": 3.0,
    "area": None,  # 空欄 = 面積なし (膜厚推定を省略)
    "area_unit": "cm2",
    "vac": 0.05,
    "eps_r": 3.9,
    "mock_mode": False,
    "output_base_dir": "",  # 空 = カレントフォルダ
    "ellip_thickness_nm": None,  # エリプソ膜厚 (空欄 = eps_r 推定なし)
    "check_updates": True,  # 起動時に GitHub Release の更新を確認する
    "play_sound": True,  # 測定完了時にビープ音を鳴らす
    "mode": "cv",  # cv = E4980B C-V, iv = Keithley 2450 I-V
    "iv_vstart": -3.0,
    "iv_vend": 3.0,
    "iv_points": 61,
    "iv_compliance_ma": 1.0,
    "iv_hold_s": 0.1,
}


# ----------------------------------------------------------------------
# 更新チェック (GitHub Release)
# ----------------------------------------------------------------------
GITHUB_REPO = "Seyanaga/e4980b-cv-automation"
LATEST_RELEASE_API = (
    "https://api.github.com/repos/{}/releases/latest".format(GITHUB_REPO)
)


def parse_version(tag):
    """'v0.2.0' / '0.2.0' を (0, 2, 0) に。解釈できなければ None。"""
    text = str(tag).strip().lstrip("vV")
    parts = text.split(".")
    try:
        nums = tuple(int(part) for part in parts)
    except ValueError:
        return None
    return nums + (0,) * (3 - len(nums)) if len(nums) < 3 else nums


def is_newer_version(latest_tag, current=__version__):
    latest = parse_version(latest_tag)
    mine = parse_version(current)
    return latest is not None and mine is not None and latest > mine


def fetch_latest_release(timeout=5, asset_name="E4980B_CV_Automation.exe"):
    """最新 Release の {"tag", "url"} を返す。失敗したら None (黙って諦める)。"""
    request = urllib.request.Request(
        LATEST_RELEASE_API,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "E4980B_CV_Automation/{}".format(__version__),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.load(response)
    except Exception:
        return None
    tag = data.get("tag_name")
    url = data.get("html_url")
    if not tag or not url:
        return None
    asset = None
    for item in data.get("assets", []):
        if item.get("name") == asset_name:
            asset = {
                "download_url": item.get("browser_download_url"),
                "size": item.get("size"),
                "digest": item.get("digest"),  # "sha256:..." (あれば)
            }
            break
    return {"tag": tag, "url": url, "asset": asset}


def download_update(asset, dest_path, timeout=60):
    """新しい exe を dest_path にダウンロードし、サイズと sha256 を検証する。"""
    request = urllib.request.Request(
        asset["download_url"],
        headers={"User-Agent": "E4980B_CV_Automation/{}".format(__version__)},
    )
    sha = hashlib.sha256()
    total = 0
    with urllib.request.urlopen(request, timeout=timeout) as response, \
            open(dest_path, "wb") as fh:
        while True:
            chunk = response.read(1024 * 256)
            if not chunk:
                break
            fh.write(chunk)
            sha.update(chunk)
            total += len(chunk)
    if asset.get("size") and total != asset["size"]:
        os.remove(dest_path)
        raise IOError(
            "ダウンロードサイズ不一致: {} != {}".format(total, asset["size"]))
    digest = asset.get("digest") or ""
    if digest.startswith("sha256:") and sha.hexdigest() != digest[7:]:
        os.remove(dest_path)
        raise IOError("sha256 が一致しません。更新を中止しました。")
    return dest_path


def build_updater_script(pid, new_exe, current_exe):
    """本体終了を待って exe を差し替え、再起動するバッチの内容。

    30秒待っても本体が終わらなければ諦めて進み、差し替えは数回リトライする。
    経過は exe と同じフォルダの update.log に残す。
    """
    log = os.path.join(os.path.dirname(current_exe), "update.log")
    return (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "set _MEIPASS2=\r\n"
        "set _PYI_ARCHIVE_FILE=\r\n"
        "set _PYI_APPLICATION_HOME_DIR=\r\n"
        "set _PYI_PARENT_PROCESS_LEVEL=\r\n"
        'echo updater start %DATE% %TIME% >> "{log}"\r\n'
        "set /a tries=0\r\n"
        ":wait\r\n"
        'tasklist /FI "PID eq {pid}" 2>nul | find "{pid}" >nul\r\n'
        "if errorlevel 1 goto replace\r\n"
        "set /a tries+=1\r\n"
        "if %tries% GEQ 30 goto replace\r\n"
        "timeout /t 1 /nobreak >nul\r\n"
        "goto wait\r\n"
        ":replace\r\n"
        "set /a tries=0\r\n"
        ":move\r\n"
        'move /y "{new}" "{current}" >> "{log}" 2>&1\r\n'
        "if not errorlevel 1 goto launch\r\n"
        "set /a tries+=1\r\n"
        "if %tries% GEQ 10 goto launch\r\n"
        "timeout /t 1 /nobreak >nul\r\n"
        "goto move\r\n"
        ":launch\r\n"
        "timeout /t 3 /nobreak >nul\r\n"
        'echo launching >> "{log}"\r\n'
        'start "" "{current}"\r\n'
        'del "%~f0"\r\n'
    ).format(pid=pid, new=new_exe, current=current_exe, log=log)


def run_update_check(parent, asset_name, close_callback):
    """起動時の更新チェック (ビューワー単体用)。

    新しい Release があれば確認ダイアログを出し、承諾されたら
    asset_name の exe をダウンロードして差し替え・再起動する。
    close_callback は差し替え前にウィンドウを閉じるための関数。
    """
    def worker():
        latest = fetch_latest_release(asset_name=asset_name)
        if latest and is_newer_version(latest["tag"]):
            parent.after(0, lambda: prompt(latest))

    def prompt(latest):
        asset = latest.get("asset")
        if getattr(sys, "frozen", False) and asset:
            if messagebox.askyesno(
                "更新があります",
                "新しいバージョン {} が公開されています (現在 v{})。\n"
                "今すぐダウンロードして再起動しますか?".format(
                    latest["tag"], __version__),
                parent=parent,
            ):
                threading.Thread(
                    target=download, args=(latest,), daemon=True).start()
        elif messagebox.askyesno(
            "更新があります",
            "新しいバージョン {} が公開されています "
            "(現在 v{})。\nダウンロードページを開きますか?".format(
                latest["tag"], __version__),
            parent=parent,
        ):
            webbrowser.open(latest["url"])

    def download(latest):
        current_exe = os.path.abspath(sys.executable)
        new_exe = current_exe + ".new"
        try:
            download_update(latest["asset"], new_exe)
            script_path = os.path.join(
                os.path.dirname(current_exe), "update_cv_viewer.bat")
            with open(script_path, "w", encoding="utf-8", newline="") as fh:
                fh.write(build_updater_script(
                    os.getpid(), new_exe, current_exe))
        except Exception as exc:
            parent.after(0, lambda: messagebox.showerror(
                "更新に失敗しました",
                "更新のダウンロードに失敗しました: {}".format(exc),
                parent=parent))
            return
        parent.after(0, lambda: apply(script_path))

    def apply(script_path):
        try:
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith(("_MEIPASS", "_PYI"))}
            subprocess.Popen(
                ["cmd", "/c", script_path],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                close_fds=True,
                env=env,
            )
        except OSError as exc:
            messagebox.showerror(
                "更新に失敗しました",
                "更新スクリプトを起動できませんでした: {}\n"
                "ダウンロード済みの .exe.new を手動で置き換えてください。".format(exc),
                parent=parent)
            return
        parent.after(3000, lambda: os._exit(0))
        close_callback()

    threading.Thread(target=worker, daemon=True).start()


class MeasurementError(Exception):
    """測定中のエラー。出力フォルダとログの場所を保持する。"""

    def __init__(self, message, out_dir=None, log_path=None):
        super().__init__(message)
        self.out_dir = out_dir
        self.log_path = log_path


# ----------------------------------------------------------------------
# config
# ----------------------------------------------------------------------
def _app_base_dir():
    """スクリプト (exe化時は exe) のあるフォルダ。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _user_config_dir():
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "E4980B_CV_Automation")
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config"
    )
    return os.path.join(xdg, "e4980b-cv-automation")


def default_config_path():
    """config.json の場所。スクリプト/exe の隣が書き込み可能ならそこ、
    そうでなければユーザーごとのアプリデータフォルダ。"""
    base = _app_base_dir()
    if os.path.isdir(base) and os.access(base, os.W_OK):
        return os.path.join(base, "config.json")
    return os.path.join(_user_config_dir(), "config.json")


def load_config(path=None):
    """config を読み込む。(config, 注意書き or None) を返す。

    ファイルが無い場合はデフォルト。壊れている場合はバックアップを残して
    デフォルトを使う。未知のキーは保持し、欠けたキーはデフォルトで補う。
    """
    path = path or default_config_path()
    config = dict(DEFAULT_CONFIG)
    if not os.path.exists(path):
        return config, None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if not isinstance(loaded, dict):
            raise ValueError("config の中身がオブジェクトではありません")
    except Exception as exc:
        backup = "{}.corrupt-{}".format(
            path, datetime.now().strftime("%Y%m%d_%H%M%S")
        )
        try:
            os.replace(path, backup)
            note = "config が壊れていたため {} に退避し、初期値で起動しました ({})".format(
                backup, exc
            )
        except OSError:
            note = "config が読めなかったため初期値で起動しました ({})".format(exc)
        return config, note
    config.update(loaded)
    config["schema_version"] = CONFIG_SCHEMA_VERSION
    return config, None


def save_config(config, path=None):
    """config を原子的に保存する (一時ファイルに書いて置換)。"""
    path = path or default_config_path()
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    data = dict(config)
    data["schema_version"] = CONFIG_SCHEMA_VERSION
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp_path, path)
    return path


def config_from_settings(settings):
    return {
        "schema_version": CONFIG_SCHEMA_VERSION,
        "ip": settings["ip"],
        "port": settings["port"],
        "device_name": settings["device_name"],
        "vstart": settings["Vstart"],
        "vend": settings["Vend"],
        "area": settings["area_val"],
        "area_unit": settings["area_unit"],
        "vac": settings["vac"],
        "eps_r": settings["eps_r"],
        "mock_mode": settings["mock_mode"],
        "output_base_dir": settings.get("output_base_dir", ""),
        "ellip_thickness_nm": settings.get("ellip_thickness_nm"),
        "check_updates": settings.get("check_updates", True),
        "play_sound": settings.get("play_sound", True),
        "mode": settings.get("mode", "cv"),
        "iv_vstart": settings.get("iv_vstart", -3.0),
        "iv_vend": settings.get("iv_vend", 3.0),
        "iv_points": settings.get("iv_points", 61),
        "iv_compliance_ma": settings.get("iv_compliance_ma", 1.0),
        "iv_hold_s": settings.get("iv_hold_s", 0.1),
    }


# ----------------------------------------------------------------------
# 入力の検証・整形
# ----------------------------------------------------------------------
_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    "{}{}".format(prefix, i) for prefix in ("COM", "LPT") for i in range(1, 10)
}


def sanitize_device_name(name):
    """デバイス名をフォルダ名・ファイル名に安全に使える形にする。"""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or ""))
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip("._ ")
    if not cleaned:
        return "unknown_device"
    if cleaned.upper() in _WINDOWS_RESERVED:
        cleaned += "_"
    return cleaned[:64]


def parse_settings(raw, mock_mode=False, output_base_dir=""):
    """GUI の文字列入力を検証して settings dict にする。

    raw: ip/port/device_name/vstart/vend/area/area_unit/vac/eps_r の文字列 dict。
    不正な入力は日本語メッセージ付き ValueError。
    """
    def _float(key, label):
        text = str(raw.get(key, "")).strip()
        try:
            return float(text)
        except ValueError:
            raise ValueError("{} を数値で入力してください: {!r}".format(label, text))

    ip = str(raw.get("ip", "")).strip()
    if not ip and not mock_mode:
        raise ValueError("IP アドレスを入力してください。")
    try:
        port = int(str(raw.get("port", "")).strip())
    except ValueError:
        raise ValueError("Port を整数で入力してください。")
    if not 1 <= port <= 65535:
        raise ValueError("Port は 1〜65535 の範囲で入力してください。")

    vstart = _float("vstart", "Vstart")
    vend = _float("vend", "Vend")
    if vstart == vend:
        raise ValueError("Vstart と Vend が同じ値です。掃引範囲を設定してください。")

    area_text = str(raw.get("area", "")).strip()
    area_val = None
    if area_text:
        try:
            area_val = float(area_text)
        except ValueError:
            raise ValueError("Gate area を数値で入力してください (空欄可)。")
        if area_val <= 0:
            raise ValueError("Gate area は正の値で入力してください。")

    vac = _float("vac", "AC amplitude")
    if vac <= 0:
        raise ValueError("AC amplitude は正の値で入力してください。")
    eps_r = _float("eps_r", "Oxide εr")
    if eps_r <= 0:
        raise ValueError("Oxide εr は正の値で入力してください。")

    ellip_text = str(raw.get("ellip_thickness_nm", "")).strip()
    ellip_thickness_nm = None
    if ellip_text:
        try:
            ellip_thickness_nm = float(ellip_text)
        except ValueError:
            raise ValueError("Ellipsometry t を数値で入力してください (空欄可)。")
        if ellip_thickness_nm <= 0:
            raise ValueError("Ellipsometry t は正の値で入力してください。")

    mode = str(raw.get("mode", "cv")).strip().lower() or "cv"
    if mode not in ("cv", "iv"):
        raise ValueError("Mode は cv か iv を選んでください。")
    def _opt_float(key, label, default):
        text = str(raw.get(key, "")).strip()
        if not text:
            return default
        try:
            return float(text)
        except ValueError:
            raise ValueError("{} を数値で入力してください: {!r}".format(label, text))
    iv_vstart = _opt_float("iv_vstart", "I-V Vstart", -3.0)
    iv_vend = _opt_float("iv_vend", "I-V Vend", 3.0)
    if iv_vstart == iv_vend:
        raise ValueError("I-V の Vstart と Vend が同じ値です。")
    iv_points = int(_opt_float("iv_points", "I-V points", 61))
    if not 2 <= iv_points <= 1001:
        raise ValueError("I-V points は 2〜1001 で入力してください。")
    iv_compliance_ma = _opt_float("iv_compliance_ma", "Compliance", 1.0)
    if iv_compliance_ma <= 0:
        raise ValueError("Compliance は正の値で入力してください。")
    iv_hold_s = _opt_float("iv_hold_s", "Hold time", 0.1)
    if iv_hold_s < 0:
        raise ValueError("Hold time は 0 以上で入力してください。")

    return {
        "mode": mode,
        "iv_vstart": iv_vstart,
        "iv_vend": iv_vend,
        "iv_points": iv_points,
        "iv_compliance_ma": iv_compliance_ma,
        "iv_hold_s": iv_hold_s,
        "ip": ip,
        "port": port,
        "device_name": str(raw.get("device_name", "")).strip() or "unknown_device",
        "Vstart": vstart,
        "Vend": vend,
        "area_val": area_val,
        "area_unit": str(raw.get("area_unit", "")).strip().lower() or "cm2",
        "vac": vac,
        "eps_r": eps_r,
        "ellip_thickness_nm": ellip_thickness_nm,
        "mock_mode": bool(mock_mode),
        "output_base_dir": str(output_base_dir or "").strip(),
    }


def area_to_m2(val, unit):
    """面積を SI (m^2) に変換する (元の実装どおり)。"""
    if val is None:
        return None
    unit = unit.lower()
    if unit == "mm2":
        return val * 1e-6
    if unit == "cm2":
        return val * 1e-4
    if unit == "m2":
        return val
    if unit.endswith("mm2"):
        return val * 1e-6
    if unit.endswith("cm2"):
        return val * 1e-4
    return val  # assume m^2


# ----------------------------------------------------------------------
# ログ
# ----------------------------------------------------------------------
class RunLogger:
    """ログファイルとコールバック (GUI表示用) の両方に書く。"""

    def __init__(self, log_path, callback=None):
        self.log_path = log_path
        self.callback = callback
        self._fh = open(log_path, "a", encoding="utf-8")

    def log(self, message, level="INFO"):
        line = "{} [{}] {}".format(
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"), level, message
        )
        try:
            self._fh.write(line + "\n")
            self._fh.flush()
        except (OSError, ValueError):
            pass
        if self.callback is not None:
            try:
                self.callback(line)
            except Exception:
                pass

    def info(self, message):
        self.log(message, "INFO")

    def warning(self, message):
        self.log(message, "WARNING")

    def error(self, message):
        self.log(message, "ERROR")

    def close(self):
        try:
            self._fh.close()
        except Exception:
            pass


# ----------------------------------------------------------------------
# 頑健な統計ヘルパー (外れ値に引っ張られない軸・膜厚推定)
# ----------------------------------------------------------------------
def _finite(values):
    return sorted(v for v in values if v is not None and math.isfinite(v))


def percentile(values, q):
    """線形補間のパーセンタイル。q は 0〜100。空なら nan。"""
    vals = _finite(values)
    if not vals:
        return float("nan")
    if len(vals) == 1:
        return vals[0]
    rank = (q / 100.0) * (len(vals) - 1)
    low = int(math.floor(rank))
    high = int(math.ceil(rank))
    if low == high:
        return vals[low]
    frac = rank - low
    return vals[low] * (1.0 - frac) + vals[high] * frac


def robust_ylim(values, low_q=0.5, high_q=99.5):
    """外れ値に引っ張られない y 軸範囲。(lo, hi, 切り捨て有無) を返す。"""
    vals = _finite(values)
    if not vals:
        return -1.0, 1.0, False
    lo = percentile(vals, low_q)
    hi = percentile(vals, high_q)
    if lo == hi:
        pad = abs(lo) * 0.1 if lo else 1.0
        lo -= pad
        hi += pad
    span = hi - lo
    lo -= span * 0.05
    hi += span * 0.05
    clipped = vals[0] < lo or vals[-1] > hi
    return lo, hi, clipped


def robust_c_plateau(points):
    """蓄積容量の頑健な推定値。

    points は (V, C, D, G) の列。|D| > 1 の点 (リーク支配で Cp が信用
    できない) と C <= 0・非有限の点を除き、残りの 95 パーセンタイルを
    プラトー推定値とする。単一点のノイズスパイクで膜厚が狂わない。
    (推定値, 使用点数, 除外点数) を返す。使用可能点が無ければ推定値は nan。
    """
    usable = []
    excluded = 0
    for point in points:
        _v, c, d, _g = point
        if (
            c is not None
            and math.isfinite(c)
            and c > 0
            and d is not None
            and math.isfinite(d)
            and abs(d) <= D_WARN_THRESHOLD
        ):
            usable.append(c)
        else:
            excluded += 1
    if not usable:
        return float("nan"), 0, excluded
    return percentile(usable, 95), len(usable), excluded


def estimate_oxide_thickness(results, area_m2, eps_r):
    """周波数ごとの膜厚推定。{freq: (t_nm, c_est, n_used, n_excluded)}。"""
    estimates = {}
    for f in FREQ_LIST:
        points = results[f]["forward"] + results[f]["reverse"]
        c_est, n_used, n_excluded = robust_c_plateau(points)
        if area_m2 is None or not math.isfinite(c_est) or c_est <= 0:
            t_nm = float("nan")
        else:
            t_nm = EPS0 * eps_r * area_m2 / c_est * 1e9
        estimates[f] = (t_nm, c_est, n_used, n_excluded)
    return estimates



def _usable_points(points):
    return sorted(
        (p for p in points
         if p[1] is not None and math.isfinite(p[1]) and p[1] > 0
         and p[2] is not None and math.isfinite(p[2])
         and abs(p[2]) <= D_WARN_THRESHOLD),
        key=lambda p: p[0],
    )


def _crossing_voltage(points, c_target):
    """C が c_target を横切る電圧 (線形補間)。複数あれば中央のもの。"""
    crossings = []
    for (v1, c1, *_), (v2, c2, *_) in zip(points, points[1:]):
        if (c1 - c_target) * (c2 - c_target) <= 0 and c1 != c2:
            crossings.append(v1 + (v2 - v1) * (c_target - c1) / (c2 - c1))
    if not crossings:
        return float("nan")
    return crossings[len(crossings) // 2]


def _max_slope_voltage(points, window=5):
    """|dC/dV| が最大になる電圧 (移動平均で平滑化した微分)。"""
    if len(points) < window + 1:
        return float("nan")
    best_v, best_slope = float("nan"), -1.0
    for i in range(len(points) - window):
        v1, c1 = points[i][0], points[i][1]
        v2, c2 = points[i + window][0], points[i + window][1]
        if v2 == v1:
            continue
        slope = abs((c2 - c1) / (v2 - v1))
        if slope > best_slope:
            best_slope, best_v = slope, (v1 + v2) / 2
    return best_v


def analyze_cv(results):
    """周波数ごとの解析サマリ。

    C_acc / C_min は頑健パーセンタイル、V_mid は C がその中点を横切る電圧、
    ヒステリシスは V_mid の順・逆差。真のフラットバンド電圧には基板ドーピングが
    必要なため、ここでは遷移電圧として報告する。
    """
    summary = {}
    for f in FREQ_LIST:
        fwd = _usable_points(results[f]["forward"])
        rev = _usable_points(results[f]["reverse"])
        all_c = [p[1] for p in fwd + rev]
        if len(all_c) < 10:
            summary[f] = None
            continue
        c_acc = percentile(all_c, 95)
        c_min = percentile(all_c, 5)
        c_mid = (c_acc + c_min) / 2
        v_mid_fwd = _crossing_voltage(fwd, c_mid)
        v_mid_rev = _crossing_voltage(rev, c_mid)
        hysteresis = (
            v_mid_rev - v_mid_fwd
            if math.isfinite(v_mid_fwd) and math.isfinite(v_mid_rev)
            else float("nan")
        )
        summary[f] = {
            "c_acc": c_acc,
            "c_min": c_min,
            "ratio": c_acc / c_min if c_min > 0 else float("nan"),
            "v_mid_fwd": v_mid_fwd,
            "v_mid_rev": v_mid_rev,
            "hysteresis": hysteresis,
            "v_slope_fwd": _max_slope_voltage(fwd),
            "v_slope_rev": _max_slope_voltage(rev),
        }
    return summary


def estimate_eps_r_from_ellipsometry(analysis, area_m2, thickness_nm):
    """エリプソ膜厚と C_acc から周波数ごとの eps_r 推定。{freq: eps_r}。"""
    estimates = {}
    if not area_m2 or not thickness_nm:
        return estimates
    for f in FREQ_LIST:
        a = analysis.get(f)
        if a and math.isfinite(a["c_acc"]):
            estimates[f] = a["c_acc"] * thickness_nm * 1e-9 / (EPS0 * area_m2)
    return estimates


def format_analysis_lines(summary, eps_estimates=None, ellip_thickness_nm=None):
    lines = [
        "Analysis summary (per frequency):",
        "  C_acc/C_min: 95th/5th percentile of usable Cp (|D| <= {:g}).".format(
            D_WARN_THRESHOLD),
        "  V_mid: voltage where C crosses (C_acc + C_min) / 2.",
        "  Hysteresis = V_mid(reverse) - V_mid(forward).",
        "  V_slope: voltage of max |dC/dV| (transition steepness point).",
        "  Note: true flatband voltage needs substrate doping;",
        "  V_mid / V_slope are transition-voltage proxies.",
        "",
    ]
    for f in FREQ_LIST:
        a = summary.get(f)
        if not a:
            lines.append("  {:>7.0f} Hz : not enough usable points".format(f))
            continue
        lines.append(
            "  {:>7.0f} Hz : C_acc={:.3e} F, C_min={:.3e} F, ratio={:.2f}".format(
                f, a["c_acc"], a["c_min"], a["ratio"]))
        lines.append(
            "             V_mid fwd={:+.3f} V, rev={:+.3f} V, "
            "hysteresis={:+.3f} V".format(
                a["v_mid_fwd"], a["v_mid_rev"], a["hysteresis"]))
        lines.append(
            "             V_slope fwd={:+.3f} V, rev={:+.3f} V".format(
                a["v_slope_fwd"], a["v_slope_rev"]))
        if eps_estimates and f in eps_estimates:
            lines.append(
                "             eps_r from ellipsometry t={:g} nm: {:.2f}".format(
                    ellip_thickness_nm, eps_estimates[f]))
    return lines


def collect_d_warnings(results):
    """|D| > 閾値 の点の集計。警告文の材料になる dict のリスト。"""
    warnings = []
    for f in FREQ_LIST:
        for direction in ("forward", "reverse"):
            points = results[f][direction]
            bad = [
                abs(p[2])
                for p in points
                if p[2] is not None and math.isfinite(p[2]) and abs(p[2]) > D_WARN_THRESHOLD
            ]
            if bad:
                warnings.append(
                    {
                        "freq": f,
                        "direction": direction,
                        "count": len(bad),
                        "total": len(points),
                        "max_abs_d": max(bad),
                    }
                )
    return warnings


def format_d_warning(w):
    return (
        "{:.0f}Hz {}: |D|>{:g} at {}/{} points (max |D|={:.3g}); "
        "Cp at those points is unreliable (leakage-dominated)".format(
            w["freq"], w["direction"], D_WARN_THRESHOLD,
            w["count"], w["total"], w["max_abs_d"],
        )
    )


# ----------------------------------------------------------------------
# 測定 (SCPI シーケンスは元コードから変更なし)
# ----------------------------------------------------------------------
def scpi_send(sock, cmd, delay=0.02):
    if not cmd.endswith("\n"):
        cmd = cmd + "\n"
    sock.sendall(cmd.encode())
    time.sleep(delay)


def scpi_recv_line(sock, timeout=1.0):
    sock.settimeout(timeout)
    data = b""
    try:
        while True:
            part = sock.recv(4096)
            if not part:
                break
            data += part
            if b"\n" in part:
                break
    except socket.timeout:
        pass
    return data.decode(errors="replace").strip()


def mock_measurement_value(v, freq, direction_factor, vstart, vend):
    """モックモードの擬似データ (元の式のまま)。"""
    center = 0.0
    sigma = max(abs(vend - vstart) / 6.0, 0.5)
    base_c = 1.2e-9 + (freq / 1e6) * 1.0e-10
    peak = 2.8e-9 * math.exp(-((v - center) ** 2) / (2.0 * sigma * sigma))
    slope = 1.5e-10 * (v - center) * direction_factor
    c = max(base_c + peak + slope, 1e-12)
    d = 0.008 + 0.002 * math.cos(v * 1.2 + freq / 1e6) + 0.001 * direction_factor
    g = (2.0 * math.pi * freq) * c * d
    return c, d, g


def _sweep_voltages(vstart, vend):
    step = (vend - vstart) / (N_POINTS - 1)
    forward = [round(vstart + i * step, 9) for i in range(N_POINTS)]
    return forward, list(reversed(forward)), step


def _run_mock(settings, results, logger, progress, abort_event):
    vstart, vend = settings["Vstart"], settings["Vend"]
    voltages_forward, voltages_reverse, _step = _sweep_voltages(vstart, vend)
    logger.info("モックモード: 実機には接続せず、擬似データを生成します。")
    done = 0
    total = len(FREQ_LIST) * 2 * N_POINTS
    for f in FREQ_LIST:
        for direction, voltages, factor in (
            ("forward", voltages_forward, 1.0),
            ("reverse", voltages_reverse, -1.0),
        ):
            logger.info("freq = {:.0f} Hz {} 開始".format(f, direction))
            for v in voltages:
                if abort_event is not None and abort_event.is_set():
                    return True
                c, d, g = mock_measurement_value(v, f, factor, vstart, vend)
                results[f][direction].append((v, c, d, g))
                done += 1
                if progress is not None:
                    progress(done, total, "{:.0f}Hz {}".format(f, direction))
    return False


def _run_instrument(settings, results, logger, progress, abort_event):
    """実機測定。戻り値 (idn, aborted)。

    エラー・中断時も finally で必ず BIAS:VOLT 0 / BIAS:STATE OFF を試みて
    からソケットを閉じる (安全側の修正)。
    """
    vstart, vend = settings["Vstart"], settings["Vend"]
    voltages_forward, voltages_reverse, _step = _sweep_voltages(vstart, vend)
    total = len(FREQ_LIST) * 2 * N_POINTS
    done = 0
    aborted = False
    idn = ""
    sock = socket.create_connection((settings["ip"], settings["port"]), timeout=10)
    try:
        scpi_send(sock, "*IDN?")
        idn = scpi_recv_line(sock)
        logger.info("Instrument IDN: {}".format(idn))

        # 共通初期設定 (元コードと同一)
        scpi_send(sock, ":FUNC:IMP:TYPE CPD")  # Cp, D (parallel)
        scpi_send(sock, ":VOLT {}".format(settings["vac"]))  # AC amplitude (Vrms)
        scpi_send(sock, ":FUNC:RANG:AUTO ON")
        scpi_send(sock, ":APER MED")
        scpi_send(sock, ":BIAS:STATE ON")  # 内部バイアス有効
        scpi_send(sock, ":INIT:CONT OFF")  # single trigger モード
        scpi_send(sock, ":ABOR")

        for f in FREQ_LIST:
            if aborted:
                break
            scpi_send(sock, ":FREQ {}".format(f))
            omega = 2.0 * math.pi * f
            for direction, voltages in (
                ("forward", voltages_forward),
                ("reverse", voltages_reverse),
            ):
                logger.info("freq = {:.0f} Hz {} 開始".format(f, direction))
                for v in voltages:
                    if abort_event is not None and abort_event.is_set():
                        aborted = True
                        logger.warning("中断要求を受けました。測定を停止します。")
                        break
                    scpi_send(sock, ":BIAS:VOLT {}".format(v))
                    time.sleep(0.02)  # 安定待ち
                    scpi_send(sock, ":ABOR")
                    scpi_send(sock, ":INIT")
                    scpi_send(sock, "*TRG")
                    scpi_send(sock, ":FETC?")
                    raw = scpi_recv_line(sock)
                    try:
                        parts = raw.split(",")
                        c = float(parts[0])
                        d = float(parts[1]) if len(parts) > 1 else 0.0
                    except Exception as exc:
                        logger.warning(
                            "Parse error for data: {!r} -> {}".format(raw, exc)
                        )
                        c = float("nan")
                        d = float("nan")
                    g = omega * c * d  # 並列伝導度推定
                    results[f][direction].append((v, c, d, g))
                    done += 1
                    if progress is not None:
                        progress(done, total, "{:.0f}Hz {}".format(f, direction))
                if aborted:
                    break
    finally:
        # エラー・中断・正常終了のいずれでもバイアスを落としてから閉じる
        for cmd in (":BIAS:VOLT 0", ":BIAS:STATE OFF"):
            try:
                scpi_send(sock, cmd)
            except Exception as exc:
                logger.warning("{} の送信に失敗しました: {}".format(cmd, exc))
        try:
            sock.close()
        except Exception:
            pass
        logger.info("BIASをOFFにしました (0V / STATE OFF)。")
    return idn, aborted


# ----------------------------------------------------------------------
# 出力 (CSV / PNG / PDF)
# ----------------------------------------------------------------------
def _unique_out_dir(base_dir, safe_device, time_tag, prefix="cvgv_report"):
    candidate = os.path.join(
        base_dir, "{}_{}_{}".format(prefix, safe_device, time_tag)
    )
    if not os.path.exists(candidate):
        return candidate
    for i in range(2, 100):
        alt = "{}_{}".format(candidate, i)
        if not os.path.exists(alt):
            return alt
    return candidate


def write_csv(csv_path, settings, results, time_tag, aborted, d_warnings):
    """CSV 保存。元の列に D 列を追加した (v0.1.0 で形式変更)。

    中断で欠けた点は空欄になる。reverse は電圧で対応付ける。
    """
    voltages_forward, _rev, step = _sweep_voltages(
        settings["Vstart"], settings["Vend"]
    )
    header = ["Vg"]
    for f in FREQ_LIST:
        header += [
            "C_{}Hz_forward[F]".format(int(f)),
            "G_{}Hz_forward[S]".format(int(f)),
            "D_{}Hz_forward".format(int(f)),
        ]
    for f in FREQ_LIST:
        header += [
            "C_{}Hz_reverse[F]".format(int(f)),
            "G_{}Hz_reverse[S]".format(int(f)),
            "D_{}Hz_reverse".format(int(f)),
        ]

    by_voltage = {}
    for f in FREQ_LIST:
        for direction in ("forward", "reverse"):
            by_voltage[(f, direction)] = {
                round(p[0], 9): p for p in results[f][direction]
            }

    with open(csv_path, "w", newline="", encoding="utf-8") as cf:
        writer = csv.writer(cf)
        writer.writerow(["Device", settings["device_name"]])
        writer.writerow(["Timestamp", time_tag])
        writer.writerow(["Version", __version__])
        writer.writerow(
            [
                "Settings",
                "Vstart={}, Vend={}, points={}, step={:.6f}, vac={}V, "
                "eps_r={}, mock={}, aborted={}".format(
                    settings["Vstart"], settings["Vend"], N_POINTS, step,
                    settings["vac"], settings["eps_r"],
                    settings["mock_mode"], aborted,
                ),
            ]
        )
        for w in d_warnings:
            writer.writerow(["Warning", format_d_warning(w)])
        writer.writerow([])
        writer.writerow(header)
        for v in voltages_forward:
            row = [v]
            for direction in ("forward", "reverse"):
                for f in FREQ_LIST:
                    point = by_voltage[(f, direction)].get(round(v, 9))
                    if point is None:
                        row += ["", "", ""]
                    else:
                        row += [point[1], point[3], point[2]]
            writer.writerow(row)


def _plot_all_sweeps(png_path, settings, results, value_index, ylabel, title):
    """全8スイープ重ね描き。y軸は外れ値に引っ張られない頑健範囲。"""
    colors = ["C0", "C1", "C2", "C3"]
    all_values = []
    for f in FREQ_LIST:
        for direction in ("forward", "reverse"):
            all_values += [p[value_index] for p in results[f][direction]]
    lo, hi, clipped = robust_ylim(all_values)

    plt.figure(figsize=(8, 5))
    plotted = False
    for idx, f in enumerate(FREQ_LIST):
        for direction, style in (("forward", "-"), ("reverse", "--")):
            points = results[f][direction]
            if not points:
                continue
            plt.plot(
                [p[0] for p in points],
                [p[value_index] for p in points],
                linestyle=style,
                color=colors[idx],
                label="{}Hz {}".format(int(f), direction),
            )
            plotted = True
    plt.xlabel("Gate Bias Vg [V]")
    plt.ylabel(ylabel)
    plt.title("{} - {}".format(title, settings["device_name"]))
    plt.ylim(lo, hi)
    if clipped:
        plt.figtext(
            0.01, 0.01,
            "y-limits: robust (0.5-99.5 percentile); outlier points may be clipped",
            fontsize=7, color="#555555",
        )
    if plotted:
        plt.legend(fontsize="small")
    plt.grid(True)
    plt.tight_layout()
    plt.savefig(png_path, dpi=300)
    plt.close()
    return clipped


def write_pdf(pdf_path, settings, results, time_tag, idn, aborted,
              d_warnings, png_cv, png_gv, thickness, analysis=None,
              eps_estimates=None):
    _fwd, _rev, step = _sweep_voltages(settings["Vstart"], settings["Vend"])
    area_m2 = (
        area_to_m2(settings["area_val"], settings["area_unit"])
        if settings["area_val"] is not None
        else None
    )
    with PdfPages(pdf_path) as pdf:
        plt.figure(figsize=(8.27, 11.69))
        plt.axis("off")
        lines = [
            "Device: {}".format(settings["device_name"]),
            "Timestamp: {}".format(time_tag),
            "Program version: {}".format(__version__),
            "Mock mode: {}".format(settings["mock_mode"]),
            "Aborted: {}".format(aborted),
            "Instrument IDN: {}".format(idn or "(mock / unknown)"),
            "",
            "Measurement settings:",
            "  Sweep: {} V -> {} V (points = {}, step = {:.6f} V)".format(
                settings["Vstart"], settings["Vend"], N_POINTS, step
            ),
            "  Frequencies: {}".format(
                ", ".join("{}Hz".format(int(f)) for f in FREQ_LIST)
            ),
            "  AC amplitude: {} V rms".format(settings["vac"]),
            "  Aperture: MED",
            "  Bias: internal (Option 001) used",
            "",
            "  Area input: {} {}".format(settings["area_val"], settings["area_unit"]),
            "  eps_r used: {}".format(settings["eps_r"]),
            "",
            "Notes:",
            "  - C from :FETC? (Cp) and D from :FETC? (dissipation).",
            "  - Gp estimated as G = 2pi f C D (parallel model).",
            "  - CSV includes D columns (format changed in v0.1.0).",
            "  - Plot y-limits use a robust percentile range;",
            "    outlier/noise points may be clipped in the figures",
            "    (all points remain in the CSV).",
        ]
        if d_warnings:
            lines += ["", "Warnings (Cp unreliable where |D| is large):"]
            lines += ["  - " + format_d_warning(w) for w in d_warnings]
        plt.text(0.02, 0.98, "\n".join(_wrap_pdf_lines(lines)), va="top", fontsize=10,
                 family="monospace")
        pdf.savefig()
        plt.close()

        for png in (png_cv, png_gv):
            img = plt.imread(png)
            plt.figure(figsize=(8.27, 11.69))
            plt.imshow(img)
            plt.axis("off")
            pdf.savefig()
            plt.close()

        plt.figure(figsize=(8.27, 11.69))
        plt.axis("off")
        lines = [
            "Estimated oxide thickness (parallel-plate approximation):",
            "",
            "Method: C estimate = 95th percentile of Cp points with",
            "  C > 0 and |D| <= {:g} (forward+reverse combined);".format(
                D_WARN_THRESHOLD
            ),
            "  t_ox = eps0 * eps_r * A / C_estimate.",
            "  (Single noisy Cmax points no longer dominate.)",
            "",
        ]
        if area_m2 is None:
            lines.append(
                "Gate area not provided or invalid -> thickness not calculated."
            )
        else:
            for f in FREQ_LIST:
                t_nm, c_est, n_used, n_excluded = thickness[f]
                lines.append(
                    "  freq {} Hz : t_ox = {:.3f} nm "
                    "(C_est={:.3e} F, used {} pts, excluded {} pts)".format(
                        int(f), t_nm, c_est, n_used, n_excluded
                    )
                )
        if analysis:
            lines += ["", ""] + format_analysis_lines(
                analysis, eps_estimates, settings.get("ellip_thickness_nm"))
        plt.text(0.02, 0.98, "\n".join(_wrap_pdf_lines(lines)), va="top", fontsize=10,
                 family="monospace")
        pdf.savefig()
        plt.close()


def _wrap_pdf_lines(lines, width=80):
    """PDF テキストページ用に長い行を折り返す (右端で見切れるのを防ぐ)。"""
    wrapped = []
    for line in lines:
        if len(line) <= width:
            wrapped.append(line)
            continue
        indent = line[: len(line) - len(line.lstrip())]
        wrapped.extend(
            textwrap.wrap(
                line,
                width=width,
                subsequent_indent=indent + "  ",
                break_long_words=False,
                break_on_hyphens=False,
            )
        )
    return wrapped


# ----------------------------------------------------------------------
# I-V (リーク電流) 測定: Keithley 2450 SMU (USB / VISA)
# ----------------------------------------------------------------------
def mock_iv_current(v):
    """モック用リーク電流: 電圧とともに指数関数的に増える擬似データ。"""
    return math.copysign(1e-10 * (math.exp(abs(v) / 0.7) - 1.0), v) if v else 0.0


def _iv_voltages(settings):
    n = int(settings.get("iv_points", 61))
    a = float(settings.get("iv_vstart", -3.0))
    b = float(settings.get("iv_vend", 3.0))
    if n == 1:
        return [a]
    return [a + (b - a) * i / (n - 1) for i in range(n)]


def _run_iv_instrument(settings, voltages, rows, logger, progress, abort_event):
    """Keithley 2450 で I-V を測る。rows に (V, I) を追加。戻り値 (idn, aborted)。"""
    try:
        import pyvisa
    except ImportError as exc:
        raise MeasurementError(
            "pyvisa がありません。NI-VISA と pyvisa を確認してください。") from exc
    rm = None
    last_exc = None
    for backend in ("", "@py"):
        try:
            rm = pyvisa.ResourceManager(backend) if backend else pyvisa.ResourceManager()
            resources = rm.list_resources()
            break
        except Exception as exc:  # NI-VISA が無い環境では @py を試す
            last_exc = exc
            rm = None
    if rm is None:
        raise MeasurementError("VISA が使えません: {}".format(last_exc))
    usb = [r for r in resources if r.upper().startswith("USB")]
    if not usb:
        raise MeasurementError(
            "USB の VISA 機器が見つかりません: {}".format(list(resources)))
    resource = next((r for r in usb if "2450" in r), usb[0])
    logger.info("SMU resource: {}".format(resource))
    inst = rm.open_resource(resource)
    inst.timeout = 5000
    aborted = False
    compliance_a = float(settings.get("iv_compliance_ma", 1.0)) * 1e-3
    try:
        idn = inst.query("*IDN?").strip()
        logger.info("SMU IDN: {}".format(idn))
        # 2450 は TSP コマンドセットで動く (SCPI の :SOUR... は構文エラー)
        inst.write("reset()")
        inst.write("smu.source.func = smu.FUNC_DC_VOLTAGE")
        inst.write("smu.measure.func = smu.FUNC_DC_CURRENT")
        inst.write("smu.measure.autorange = smu.ON")
        inst.write("smu.measure.terminals = smu.TERMINALS_REAR")
        # 電流上限 (コンプライアンス): 試料を壊さないための保護
        inst.write("smu.source.ilimit.level = {}".format(compliance_a))
        inst.write("smu.source.level = 0")
        inst.write("smu.source.output = smu.ON")
        hold = float(settings.get("iv_hold_s", 0.1))
        for idx, v in enumerate(voltages):
            if abort_event is not None and abort_event.is_set():
                aborted = True
                break
            inst.write("smu.source.level = {}".format(v))
            if hold > 0:
                time.sleep(hold)
            reply = inst.query("print(smu.measure.read())").strip()
            current = float(reply.split(",")[0])
            rows.append((v, current))
            if progress:
                progress(idx + 1, len(voltages), "I-V")
        return idn, aborted
    finally:
        # 安全のため必ず電圧 0・出力 OFF にしてから閉じる
        for cmd in ("smu.source.level = 0", "smu.source.output = smu.OFF",
                    "smu.source.level = 0"):
            try:
                inst.write(cmd)
            except Exception:
                pass
        logger.info("SMU shutdown sent: level 0, output OFF")
        try:
            inst.close()
        except Exception:
            pass
        try:
            rm.close()
        except Exception:
            pass


def run_iv_measurement(settings, log_callback=None, progress_callback=None,
                       abort_event=None):
    """Keithley 2450 でリーク電流 I-V を測り CSV/PNG/PDF/ログを出す。"""
    safe_device = sanitize_device_name(settings["device_name"])
    if settings.get("mock_mode"):
        safe_device = "MOCK_" + safe_device
    base_dir = settings.get("output_base_dir") or os.getcwd()
    os.makedirs(base_dir, exist_ok=True)
    time_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = _unique_out_dir(base_dir, safe_device, time_tag, prefix="iv_report")
    os.makedirs(out_dir, exist_ok=True)
    csv_file = os.path.join(out_dir, "{}_iv_{}.csv".format(safe_device, time_tag))
    png_iv = os.path.join(out_dir, "{}_IV_{}.png".format(safe_device, time_tag))
    pdf_report = os.path.join(out_dir, "{}_iv_report_{}.pdf".format(safe_device, time_tag))
    log_file = os.path.join(out_dir, "{}_iv_log_{}.log".format(safe_device, time_tag))
    logger = RunLogger(log_file, callback=log_callback)
    voltages = _iv_voltages(settings)
    rows = []
    idn = ""
    aborted = False
    try:
        logger.info("Keithley 2450 I-V 測定 v{} 開始".format(__version__))
        logger.info(
            "設定: device={!r} Vstart={} Vend={} points={} compliance={}mA "
            "hold={}s mock={}".format(
                settings["device_name"], settings.get("iv_vstart"),
                settings.get("iv_vend"), len(voltages),
                settings.get("iv_compliance_ma"), settings.get("iv_hold_s"),
                settings["mock_mode"]))
        try:
            if settings["mock_mode"]:
                for idx, v in enumerate(voltages):
                    if abort_event is not None and abort_event.is_set():
                        aborted = True
                        break
                    rows.append((v, mock_iv_current(v)))
                    if progress_callback:
                        progress_callback(idx + 1, len(voltages), "I-V")
            else:
                idn, aborted = _run_iv_instrument(
                    settings, voltages, rows, logger, progress_callback, abort_event)
        except MeasurementError:
            raise
        except Exception as exc:
            logger.error("通信/測定中にエラー: {}".format(exc))
            raise MeasurementError(
                "通信/測定中にエラー: {}".format(exc),
                out_dir=out_dir, log_path=log_file) from exc
        if aborted:
            logger.warning("測定は中断されました。そこまでのデータでレポートを作成します。")
        area_cm2 = None
        if settings.get("area_val") is not None:
            area_m2 = area_to_m2(settings["area_val"], settings["area_unit"])
            area_cm2 = area_m2 * 1e4 if area_m2 else None
        with open(csv_file, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["# device", settings["device_name"]])
            writer.writerow(["# mode", "iv (Keithley 2450)"])
            writer.writerow(["# mock", settings["mock_mode"]])
            writer.writerow(["# aborted", aborted])
            writer.writerow(["V [V]", "I [A]", "J [A/cm2]"])
            for v, i in rows:
                j = i / area_cm2 if area_cm2 else ""
                writer.writerow([v, i, j])
        logger.info("CSV saved: {}".format(csv_file))
        # プロット: 線形と片対数
        fig, axes = plt.subplots(1, 2, figsize=(10, 4))
        if rows:
            vs = [r[0] for r in rows]
            is_ = [r[1] for r in rows]
            axes[0].plot(vs, is_, "o-", ms=3)
            axes[0].set_xlabel("V [V]"); axes[0].set_ylabel("I [A]")
            axes[0].set_title("I-V (linear)"); axes[0].grid(True, alpha=0.3)
            axes[1].semilogy(vs, [abs(x) for x in is_], "o-", ms=3)
            axes[1].set_xlabel("V [V]"); axes[1].set_ylabel("|I| [A]")
            axes[1].set_title("I-V (log |I|)"); axes[1].grid(True, alpha=0.3)
        fig.suptitle("I-V - {}".format(settings["device_name"]))
        fig.tight_layout()
        fig.savefig(png_iv, dpi=150)
        plt.close(fig)
        logger.info("Saved I-V plot: {}".format(png_iv))
        with PdfPages(pdf_report) as pdf:
            fig = plt.figure(figsize=(8.27, 11.69))
            fig.text(0.08, 0.95, "I-V report - {}".format(settings["device_name"]),
                     fontsize=14, weight="bold", va="top")
            lines = [
                "Date: {}".format(time_tag),
                "Instrument: {}".format(idn or "(mock / unknown)"),
                "Vstart: {} V, Vend: {} V, points: {}".format(
                    settings.get("iv_vstart"), settings.get("iv_vend"), len(voltages)),
                "Compliance: {} mA, hold: {} s".format(
                    settings.get("iv_compliance_ma"), settings.get("iv_hold_s")),
                "Mock mode: {}".format(settings["mock_mode"]),
                "Aborted: {}".format(aborted),
                "Points measured: {}".format(len(rows)),
            ]
            if rows:
                vmax = max(rows, key=lambda r: abs(r[0]))
                lines.append("I at max |V| ({} V): {:.3e} A".format(vmax[0], vmax[1]))
            fig.text(0.08, 0.88, "\n".join(lines), fontsize=10, va="top")
            pdf.savefig(fig); plt.close(fig)
            img = plt.imread(png_iv)
            fig = plt.figure(figsize=(8.27, 5.8))
            plt.imshow(img); plt.axis("off"); fig.tight_layout()
            pdf.savefig(fig); plt.close(fig)
        logger.info("PDF report saved: {}".format(pdf_report))
        logger.info("すべて完了しました。")
        return {
            "out_dir": out_dir, "csv_file": csv_file, "png_cv": png_iv,
            "png_gv": png_iv, "pdf_report": pdf_report, "log_file": log_file,
            "results": rows, "aborted": aborted, "idn": idn,
        }
    finally:
        logger.close()



def run_measurement(settings, log_callback=None, progress_callback=None,
                    abort_event=None):
    """測定からレポート生成までを実行する。GUI からもテストからも呼べる。

    戻り値: out_dir / csv_file / png_cv / png_gv / pdf_report / log_file /
    results / d_warnings / aborted / idn を含む dict。
    測定エラー時は MeasurementError (out_dir・log_path 付き) を送出する。
    中断時はそこまでのデータでレポートを作り、aborted=True で返す。
    """
    if settings.get("mode") == "iv":
        return run_iv_measurement(
            settings, log_callback, progress_callback, abort_event)
    safe_device = sanitize_device_name(settings["device_name"])
    if settings.get("mock_mode"):
        safe_device = "MOCK_" + safe_device
    base_dir = settings.get("output_base_dir") or os.getcwd()
    os.makedirs(base_dir, exist_ok=True)
    time_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = _unique_out_dir(base_dir, safe_device, time_tag)
    os.makedirs(out_dir, exist_ok=True)

    csv_file = os.path.join(
        out_dir, "{}_multifreq_cv_{}.csv".format(safe_device, time_tag))
    png_cv = os.path.join(
        out_dir, "{}_CV_all_{}.png".format(safe_device, time_tag))
    png_gv = os.path.join(
        out_dir, "{}_GV_all_{}.png".format(safe_device, time_tag))
    pdf_report = os.path.join(
        out_dir, "{}_report_{}.pdf".format(safe_device, time_tag))
    log_file = os.path.join(
        out_dir, "{}_log_{}.log".format(safe_device, time_tag))

    logger = RunLogger(log_file, callback=log_callback)
    results = {f: {"forward": [], "reverse": []} for f in FREQ_LIST}
    _fwd, _rev, step = _sweep_voltages(settings["Vstart"], settings["Vend"])
    idn = ""
    aborted = False
    try:
        logger.info("E4980B 自動 C-V/G-V 測定 v{} 開始".format(__version__))
        logger.info(
            "設定: device={!r} ip={} port={} Vstart={} Vend={} points={} "
            "step={:.6f} freqs={} vac={}Vrms area={} {} eps_r={} mock={}".format(
                settings["device_name"], settings["ip"], settings["port"],
                settings["Vstart"], settings["Vend"], N_POINTS, step,
                [int(f) for f in FREQ_LIST], settings["vac"],
                settings["area_val"], settings["area_unit"],
                settings["eps_r"], settings["mock_mode"],
            )
        )
        logger.info("出力フォルダ: {}".format(out_dir))
        try:
            if settings["mock_mode"]:
                aborted = _run_mock(
                    settings, results, logger, progress_callback, abort_event)
            else:
                idn, aborted = _run_instrument(
                    settings, results, logger, progress_callback, abort_event)
        except Exception as exc:
            logger.error("通信/測定中にエラー: {}".format(exc))
            raise MeasurementError(
                "通信/測定中にエラー: {}".format(exc),
                out_dir=out_dir, log_path=log_file,
            ) from exc

        if aborted:
            logger.warning("測定は中断されました。そこまでのデータでレポートを作成します。")

        d_warnings = collect_d_warnings(results)
        for w in d_warnings:
            logger.warning(
                "D警告: " + format_d_warning(w)
                + " (|D|が大きい点のCpはリーク支配で信用できません)"
            )

        write_csv(csv_file, settings, results, time_tag, aborted, d_warnings)
        logger.info("CSV saved: {}".format(csv_file))

        clipped_cv = _plot_all_sweeps(
            png_cv, settings, results, 1, "Cp [F]", "C-V (all 8 sweeps)")
        logger.info("Saved C-V plot: {}{}".format(
            png_cv, " (y軸は頑健範囲・外れ値クリップあり)" if clipped_cv else ""))
        clipped_gv = _plot_all_sweeps(
            png_gv, settings, results, 3, "Gp [S]", "G-V (all 8 sweeps)")
        logger.info("Saved G-V plot: {}{}".format(
            png_gv, " (y軸は頑健範囲・外れ値クリップあり)" if clipped_gv else ""))

        area_m2 = (
            area_to_m2(settings["area_val"], settings["area_unit"])
            if settings["area_val"] is not None
            else None
        )
        thickness = estimate_oxide_thickness(results, area_m2, settings["eps_r"])
        analysis = analyze_cv(results)
        eps_estimates = estimate_eps_r_from_ellipsometry(
            analysis, area_m2, settings.get("ellip_thickness_nm"))
        for line in format_analysis_lines(
                analysis, eps_estimates, settings.get("ellip_thickness_nm")):
            if line.strip():
                logger.info(line)
        write_pdf(pdf_report, settings, results, time_tag, idn, aborted,
                  d_warnings, png_cv, png_gv, thickness, analysis, eps_estimates)
        logger.info("PDF report saved: {}".format(pdf_report))
        logger.info("すべて完了しました。")
        return {
            "out_dir": out_dir,
            "csv_file": csv_file,
            "png_cv": png_cv,
            "png_gv": png_gv,
            "pdf_report": pdf_report,
            "log_file": log_file,
            "results": results,
            "d_warnings": d_warnings,
            "analysis": analysis,
            "eps_estimates": eps_estimates,
            "aborted": aborted,
            "idn": idn,
        }
    finally:
        logger.close()


# ----------------------------------------------------------------------
# GUI (測定後も開いたまま。次の測定をそのまま開始できる)
# ----------------------------------------------------------------------
def open_path(path):
    """フォルダ/ファイルを既定のアプリで開く。"""
    if hasattr(os, "startfile"):  # Windows
        os.startfile(path)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def play_completion_sound():
    """測定完了のビープ音 (Windows のみ、失敗しても無視)。"""
    try:
        import winsound
        now = datetime.now()
        if now.month == 12 and 20 <= now.day <= 25:
            # ジングルベル (E E E / E E E / E G C D E)
            melody = [(1319, 200), (1319, 200), (1319, 400),
                      (1319, 200), (1319, 200), (1319, 400),
                      (1319, 200), (1568, 200), (1047, 300), (1175, 100),
                      (1319, 600)]
            for freq, dur in melody:
                winsound.Beep(freq, dur)
        else:
            for freq in (880, 1175, 1568):
                winsound.Beep(freq, 180)
    except Exception:
        pass


class App:
    FIELDS = [
        ("Mode (cv=E4980B / iv=2450)", "mode"),
        ("E4980B IP", "ip"),
        ("Port", "port"),
        ("Device name", "device_name"),
        ("Vstart [V]", "vstart"),
        ("Vend [V]", "vend"),
        ("Gate area", "area"),
        ("Area unit", "area_unit"),
        ("AC amplitude [Vrms]", "vac"),
        ("Oxide εr", "eps_r"),
        ("Ellipsometry t [nm]", "ellip_thickness_nm"),
        ("I-V Vstart [V]", "iv_vstart"),
        ("I-V Vend [V]", "iv_vend"),
        ("I-V points", "iv_points"),
        ("I-V compliance [mA]", "iv_compliance_ma"),
        ("I-V hold [s]", "iv_hold_s"),
    ]

    def __init__(self, root, config, config_path, config_note=None):
        self.root = root
        self.config_path = config_path
        self.queue = queue.Queue()
        self.abort_event = None
        self.worker = None
        self.running = False
        self.close_after_done = False
        self.last_out_dir = None
        self.last_pdf = None
        self._loading = True

        root.title("E4980B 自動 C-V/G-V 測定 v{}".format(__version__))
        root.minsize(640, 560)

        form = ttk.Frame(root, padding=12)
        form.pack(fill="both", expand=True)
        form.columnconfigure(1, weight=1)

        ttk.Label(
            form,
            text="E4980B 自動 C-V/G-V 測定 v{}".format(__version__),
            font=("Segoe UI", 12, "bold"),
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 10))

        def _text(value):
            return "" if value is None else str(value)

        self.vars = {
            "mode": tk.StringVar(value=_text(config.get("mode")) or "cv"),
            "iv_vstart": tk.StringVar(value=_text(config.get("iv_vstart"))),
            "iv_vend": tk.StringVar(value=_text(config.get("iv_vend"))),
            "iv_points": tk.StringVar(value=_text(config.get("iv_points"))),
            "iv_compliance_ma": tk.StringVar(value=_text(config.get("iv_compliance_ma"))),
            "iv_hold_s": tk.StringVar(value=_text(config.get("iv_hold_s"))),
            "ip": tk.StringVar(value=_text(config.get("ip"))),
            "port": tk.StringVar(value=_text(config.get("port"))),
            "device_name": tk.StringVar(value=_text(config.get("device_name"))),
            "vstart": tk.StringVar(value=_text(config.get("vstart"))),
            "vend": tk.StringVar(value=_text(config.get("vend"))),
            "area": tk.StringVar(value=_text(config.get("area"))),
            "area_unit": tk.StringVar(value=_text(config.get("area_unit")) or "cm2"),
            "vac": tk.StringVar(value=_text(config.get("vac"))),
            "eps_r": tk.StringVar(value=_text(config.get("eps_r"))),
            "ellip_thickness_nm": tk.StringVar(
                value=_text(config.get("ellip_thickness_nm"))),
        }
        self.mock_var = tk.BooleanVar(value=bool(config.get("mock_mode")))
        self.output_var = tk.StringVar(value=_text(config.get("output_base_dir")))

        self.widgets = {}
        for row, (label_text, key) in enumerate(self.FIELDS, start=1):
            ttk.Label(form, text=label_text).grid(
                row=row, column=0, sticky="w", padx=(0, 8), pady=3)
            if key == "area_unit":
                widget = ttk.Combobox(
                    form, textvariable=self.vars[key],
                    values=("mm2", "cm2", "m2"), state="readonly", width=22)
            elif key == "mode":
                widget = ttk.Combobox(
                    form, textvariable=self.vars[key],
                    values=("cv", "iv"), state="readonly", width=22)
            else:
                widget = ttk.Entry(form, textvariable=self.vars[key], width=24)
            widget.grid(row=row, column=1, columnspan=2, sticky="ew", pady=3)
            self.widgets[key] = widget

        row = len(self.FIELDS) + 1
        ttk.Label(form, text="出力フォルダ").grid(
            row=row, column=0, sticky="w", padx=(0, 8), pady=3)
        self.output_entry = ttk.Entry(form, textvariable=self.output_var)
        self.output_entry.grid(row=row, column=1, sticky="ew", pady=3)
        self.browse_button = ttk.Button(
            form, text="参照…", command=self._browse_output)
        self.browse_button.grid(row=row, column=2, sticky="e", padx=(8, 0), pady=3)

        row += 1
        self.mock_check = ttk.Checkbutton(
            form, text="モックモードで実行する（実機に接続しない）",
            variable=self.mock_var)
        self.mock_check.grid(row=row, column=0, columnspan=2, sticky="w", pady=(6, 2))
        self.sound_var = tk.BooleanVar(value=bool(config.get("play_sound", True)))
        self.sound_check = ttk.Checkbutton(
            form, text="測定完了時に音を鳴らす", variable=self.sound_var)
        self.sound_check.grid(row=row, column=2, sticky="e", pady=(6, 2))
        ttk.Label(
            form,
            text="面積は空欄なら省略できます。設定は自動で保存され、次回起動時に復元されます。",
            foreground="#555555",
        ).grid(row=row + 1, column=0, columnspan=3, sticky="w", pady=(0, 6))

        row += 2
        button_frame = ttk.Frame(form)
        button_frame.grid(row=row, column=0, columnspan=3, sticky="ew", pady=(2, 6))
        self.start_button = ttk.Button(
            button_frame, text="測定開始", command=self._start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(
            button_frame, text="停止", command=self._stop, state="disabled")
        self.stop_button.pack(side="left", padx=(8, 0))
        self.viewer_button = ttk.Button(
            button_frame, text="CSVビューワー", command=self._open_viewer)
        self.viewer_button.pack(side="left", padx=(8, 0))
        self.open_folder_button = ttk.Button(
            button_frame, text="出力フォルダを開く",
            command=lambda: self._open(self.last_out_dir), state="disabled")
        self.open_folder_button.pack(side="right")
        self.open_pdf_button = ttk.Button(
            button_frame, text="PDFを開く",
            command=lambda: self._open(self.last_pdf), state="disabled")
        self.open_pdf_button.pack(side="right", padx=(0, 8))

        row += 1
        self.progress = ttk.Progressbar(form, mode="determinate", maximum=100)
        self.progress.grid(row=row, column=0, columnspan=3, sticky="ew", pady=(0, 4))
        self.status_var = tk.StringVar(value="必要事項を入力してください。")
        ttk.Label(form, textvariable=self.status_var).grid(
            row=row + 1, column=0, columnspan=3, sticky="w", pady=(0, 6))

        log_row = row + 2
        form.rowconfigure(log_row, weight=1)
        self.log_text = tk.Text(form, height=12, state="disabled", wrap="word")
        self.log_text.grid(row=log_row, column=0, columnspan=3, sticky="nsew")
        scrollbar = ttk.Scrollbar(form, orient="vertical",
                                  command=self.log_text.yview)
        scrollbar.grid(row=log_row, column=3, sticky="ns")
        self.log_text.configure(yscrollcommand=scrollbar.set)

        self._loading = False

        if config_note:
            self._append_log(config_note)
        self._append_log("config: {}".format(self.config_path))
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.after(100, self._poll_queue)
        self.check_updates = config.get("check_updates", True)
        if self.check_updates:
            threading.Thread(target=self._check_updates, daemon=True).start()

    def _check_updates(self):
        latest = fetch_latest_release()
        if latest and is_newer_version(latest["tag"]):
            self.queue.put(("update", latest))

    def _on_update_available(self, latest):
        self._append_log(
            "新しいバージョン {} が公開されています: {}".format(
                latest["tag"], latest["url"]))
        asset = latest.get("asset")
        if getattr(sys, "frozen", False) and asset:
            if messagebox.askyesno(
                "更新があります",
                "新しいバージョン {} が公開されています (現在 v{})。\n"
                "今すぐダウンロードして再起動しますか?".format(
                    latest["tag"], __version__),
                parent=self.root,
            ):
                self.status_var.set("更新をダウンロード中…")
                threading.Thread(
                    target=self._download_and_apply_update,
                    args=(latest,), daemon=True).start()
        elif messagebox.askyesno(
            "更新があります",
            "新しいバージョン {} が公開されています "
            "(現在 v{})。\nダウンロードページを開きますか?".format(
                latest["tag"], __version__),
            parent=self.root,
        ):
            webbrowser.open(latest["url"])

    def _download_and_apply_update(self, latest):
        current_exe = os.path.abspath(sys.executable)
        new_exe = current_exe + ".new"
        try:
            download_update(latest["asset"], new_exe)
        except Exception as exc:
            self.queue.put(("log", "更新のダウンロードに失敗しました: {}".format(exc)))
            self.queue.put(("update_failed", str(exc)))
            return
        script_path = os.path.join(
            os.path.dirname(current_exe), "update_e4980b.bat")
        try:
            with open(script_path, "w", encoding="utf-8", newline="") as fh:
                fh.write(build_updater_script(os.getpid(), new_exe, current_exe))
        except Exception as exc:
            self.queue.put(("log", "更新スクリプトの作成に失敗しました: {}".format(exc)))
            self.queue.put(("update_failed", str(exc)))
            return
        self.queue.put(("update_ready", script_path))

    def _apply_update(self, script_path):
        self._append_log("更新を適用して再起動します。")
        self._save_config_quiet()
        try:
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith(("_MEIPASS", "_PYI"))}
            subprocess.Popen(
                ["cmd", "/c", script_path],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                close_fds=True,
                env=env,
            )
        except OSError as exc:
            self._append_log("更新スクリプトの起動に失敗しました: {}".format(exc))
            messagebox.showerror(
                "更新に失敗しました",
                "更新スクリプトを起動できませんでした: {}\n"
                "ダウンロード済みの .exe.new を手動で置き換えてください。".format(exc),
                parent=self.root)
            return
        # 通常終了で PyInstaller の一時フォルダ掃除を済ませる。
        # 残ってしまった場合の保険として少し待ってから強制終了する。
        self.root.after(3000, lambda: os._exit(0))
        self.root.destroy()

    # ---- config ----
    def _raw_fields(self):
        return {key: var.get() for key, var in self.vars.items()}

    def _save_config_quiet(self):
        # 保存タイミングは測定開始時とウィンドウを閉じる時だけ
        try:
            settings = parse_settings(
                self._raw_fields(), self.mock_var.get(), self.output_var.get())
            settings["check_updates"] = self.check_updates
            settings["play_sound"] = bool(self.sound_var.get())
        except ValueError:
            return  # 入力途中の不正値は保存せず、最後の正常値を残す
        try:
            save_config(config_from_settings(settings), self.config_path)
        except OSError as exc:
            self._append_log("config 保存に失敗しました: {}".format(exc))

    # ---- 操作 ----
    def _browse_output(self):
        chosen = filedialog.askdirectory(
            title="出力フォルダ (この中に測定ごとのフォルダを作ります)",
            initialdir=self.output_var.get() or os.getcwd(),
        )
        if chosen:
            self.output_var.set(chosen)

    def _open(self, path):
        if not path:
            return
        try:
            open_path(path)
        except OSError as exc:
            messagebox.showerror("開けませんでした", str(exc), parent=self.root)

    def _append_log(self, line):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _set_running(self, running):
        self.running = running
        state = "disabled" if running else "normal"
        for widget in self.widgets.values():
            if isinstance(widget, ttk.Combobox):
                widget.configure(state="disabled" if running else "readonly")
            else:
                widget.configure(state=state)
        self.output_entry.configure(state=state)
        self.browse_button.configure(state=state)
        self.mock_check.configure(state=state)
        self.start_button.configure(state="disabled" if running else "normal")
        self.stop_button.configure(state="normal" if running else "disabled")

    def _start(self):
        if self.running:
            return
        try:
            settings = parse_settings(
                self._raw_fields(), self.mock_var.get(), self.output_var.get())
            settings["check_updates"] = self.check_updates
            settings["play_sound"] = bool(self.sound_var.get())
        except ValueError as exc:
            messagebox.showerror("入力エラー", str(exc), parent=self.root)
            return
        try:
            save_config(config_from_settings(settings), self.config_path)
        except OSError as exc:
            self._append_log("config 保存に失敗しました: {}".format(exc))
        self.abort_event = threading.Event()
        self._set_running(True)
        self.progress.configure(value=0)
        self.status_var.set("測定中…")
        self._append_log("---- 測定開始 ----")

        def log_callback(line):
            self.queue.put(("log", line))

        def progress_callback(done, total, label):
            self.queue.put(("progress", done, total, label))

        def worker():
            try:
                result = run_measurement(
                    settings,
                    log_callback=log_callback,
                    progress_callback=progress_callback,
                    abort_event=self.abort_event,
                )
                self.queue.put(("done", result))
            except Exception as exc:  # MeasurementError 含む
                self.queue.put(("error", exc))

        self.worker = threading.Thread(target=worker, daemon=True)
        self.worker.start()

    def _open_viewer(self):
        CsvViewer(self.root, initial_dir=self.output_var.get())

    def _stop(self):
        if self.abort_event is not None:
            self.abort_event.set()
            self.stop_button.configure(state="disabled")
            self.status_var.set("停止中… (現在の点の測定後に止まります)")
            self._append_log("停止を要求しました。")

    def _poll_queue(self):
        try:
            while True:
                item = self.queue.get_nowait()
                kind = item[0]
                if kind == "log":
                    self._append_log(item[1])
                elif kind == "progress":
                    _k, done, total, label = item
                    self.progress.configure(
                        value=(100.0 * done / total) if total else 0)
                    self.status_var.set(
                        "測定中… {} ({}/{})".format(label, done, total))
                elif kind == "done":
                    self._on_done(item[1])
                elif kind == "error":
                    self._on_error(item[1])
                elif kind == "update":
                    self._on_update_available(item[1])
                elif kind == "update_ready":
                    self._apply_update(item[1])
                elif kind == "update_failed":
                    self.status_var.set("更新に失敗しました。ログを確認してください。")
                    messagebox.showerror(
                        "更新に失敗しました", item[1], parent=self.root)
        except queue.Empty:
            pass
        except Exception:
            pass
        finally:
            self.root.after(100, self._poll_queue)

    def _on_done(self, result):
        self._set_running(False)
        self.last_out_dir = result["out_dir"]
        self.last_pdf = result["pdf_report"]
        self.open_folder_button.configure(state="normal")
        self.open_pdf_button.configure(state="normal")
        if result["aborted"]:
            self.status_var.set("中断しました。レポートは保存済みです。次の測定を開始できます。")
        else:
            self.status_var.set("完了しました。次の測定を開始できます。")
            if self.sound_var.get():
                threading.Thread(target=play_completion_sound, daemon=True).start()
        if result["d_warnings"]:
            self._append_log(
                "警告: |D| が大きい点があります。ログとレポートの警告を確認してください。")

    def _on_error(self, exc):
        self._set_running(False)
        out_dir = getattr(exc, "out_dir", None)
        if out_dir:
            self.last_out_dir = out_dir
            self.open_folder_button.configure(state="normal")
        self.status_var.set("エラーで停止しました。設定を見直して再開できます。")
        self._append_log("エラー: {}".format(exc))
        messagebox.showerror("測定エラー", str(exc), parent=self.root)

    def _on_close(self):
        if self.running:
            if not messagebox.askyesno(
                "測定中です",
                "測定を中断して終了しますか?\n"
                "(バイアスをOFFにしてから終了します)",
                parent=self.root,
            ):
                return
            self.close_after_done = True
            self._stop()
            # 完了を待ってから閉じる
            self.root.after(200, self._close_when_done)
            return
        self._save_config_quiet()
        self.root.destroy()

    def _close_when_done(self):
        if self.running:
            self.root.after(200, self._close_when_done)
            return
        self._save_config_quiet()
        self.root.destroy()


# ----------------------------------------------------------------------
# CSV ビューワー: サンプルフォルダから選んで重ね描き・再計算
# ----------------------------------------------------------------------
def parse_cv_csv(path):
    """測定 CSV を results 形式 {freq: {direction: [(V,C,D,G)]}} に読む。"""
    results = {f: {"forward": [], "reverse": []} for f in FREQ_LIST}
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as fh:
        rows = list(csv.reader(fh))
    header_idx = None
    for i, row in enumerate(rows):
        if row and row[0].strip() == "Vg":
            header_idx = i
            break
    if header_idx is None:
        raise ValueError("Vg ヘッダが見つかりません: {}".format(path))
    header = [h.strip() for h in rows[header_idx]]
    col = {}
    for idx, name in enumerate(header):
        col[name] = idx
    for row in rows[header_idx + 1:]:
        if not row or not row[0].strip():
            continue
        try:
            v = float(row[0])
        except ValueError:
            continue
        for f in FREQ_LIST:
            for direction in ("forward", "reverse"):
                c_key = "C_{}Hz_{}[F]".format(int(f), direction)
                if c_key not in col:
                    continue
                def _get(key):
                    j = col.get(key)
                    if j is None or j >= len(row) or not row[j].strip():
                        return float("nan")
                    try:
                        return float(row[j])
                    except ValueError:
                        return float("nan")
                c = _get(c_key)
                g = _get("G_{}Hz_{}[S]".format(int(f), direction))
                d = _get("D_{}Hz_{}".format(int(f), direction))
                if c == c:  # not NaN
                    results[f][direction].append((v, c, d, g))
    return results


def scan_samples(base_dir):
    """base_dir の一つ下のフォルダ内の CSV をサンプルとして列挙する。

    戻り値: [(表示名, CSVパス)]。フォルダ内に複数 CSV があれば
    「フォルダ名 / ファイル名」で区別する。
    """
    samples = []
    if not base_dir or not os.path.isdir(base_dir):
        return samples
    for name in sorted(os.listdir(base_dir)):
        sub = os.path.join(base_dir, name)
        if not os.path.isdir(sub):
            continue
        csvs = sorted(
            fn for fn in os.listdir(sub)
            if fn.lower().endswith(".csv")
            and os.path.isfile(os.path.join(sub, fn)))
        display = name
        for prefix in ("cvgv_report_", "iv_report_"):
            if display.startswith(prefix):
                display = display[len(prefix):]
                break
        for fn in csvs:
            label = display if len(csvs) == 1 else "{} / {}".format(display, fn)
            samples.append((label, os.path.join(sub, fn)))
    return samples


class CsvViewer:
    """サンプル選択・重ね描き・膜厚/比誘電率の再計算ウィンドウ。"""

    def __init__(self, parent, initial_dir=""):
        self.win = tk.Toplevel(parent)
        self.win.title("CSVビューワー")
        self.win.geometry("1180x720")
        self.samples = []
        self.cache = {}

        top = ttk.Frame(self.win, padding=8)
        top.pack(side="top", fill="x")
        ttk.Label(top, text="基準フォルダ").pack(side="left")
        self.base_var = tk.StringVar(value=initial_dir or os.getcwd())
        ttk.Entry(top, textvariable=self.base_var, width=60).pack(
            side="left", padx=6, fill="x", expand=True)
        ttk.Button(top, text="参照…", command=self._browse).pack(side="left")
        ttk.Button(top, text="再スキャン", command=self._scan).pack(
            side="left", padx=(6, 0))

        body = ttk.PanedWindow(self.win, orient="horizontal")
        body.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        left = ttk.Frame(body, width=340)
        body.add(left, weight=0)
        ttk.Label(left, text="サンプル (複数選択可)").pack(anchor="w")
        self.listbox = tk.Listbox(left, selectmode="extended", height=14,
                                  exportselection=False)
        self.listbox.pack(fill="both", expand=True)
        self.listbox.bind("<<ListboxSelect>>", lambda _e: self._redraw())

        opts = ttk.LabelFrame(left, text="表示", padding=6)
        opts.pack(fill="x", pady=6)
        self.freq_vars = {}
        for f in FREQ_LIST:
            var = tk.BooleanVar(value=True)
            self.freq_vars[f] = var
            ttk.Checkbutton(
                opts, text="{:g} Hz".format(f), variable=var,
                command=self._redraw).pack(anchor="w")
        self.dir_vars = {}
        for direction, label in (("forward", "forward"), ("reverse", "reverse")):
            var = tk.BooleanVar(value=True)
            self.dir_vars[direction] = var
            ttk.Checkbutton(
                opts, text=label, variable=var,
                command=self._redraw).pack(anchor="w")
        for label, attr, default in (
                ("Vmin [V]", "vmin_var", ""), ("Vmax [V]", "vmax_var", "")):
            row = ttk.Frame(opts)
            row.pack(fill="x", pady=2)
            ttk.Label(row, text=label, width=10).pack(side="left")
            var = tk.StringVar(value=default)
            setattr(self, attr, var)
            ttk.Entry(row, textvariable=var, width=10).pack(side="left")

        calc = ttk.LabelFrame(left, text="再計算", padding=6)
        calc.pack(fill="x")
        for label, attr, default in (
                ("面積 [cm2]", "area_var", "0.0013"),
                ("比誘電率 eps_r", "eps_var", "8.5"),
                ("膜厚 [nm]", "thick_var", "10")):
            row = ttk.Frame(calc)
            row.pack(fill="x", pady=2)
            ttk.Label(row, text=label, width=14).pack(side="left")
            var = tk.StringVar(value=default)
            setattr(self, attr, var)
            ttk.Entry(row, textvariable=var, width=10).pack(side="left")
        ttk.Button(calc, text="再計算して表示", command=self._redraw).pack(
            fill="x", pady=(4, 0))

        right = ttk.Frame(body)
        body.add(right, weight=1)
        self.plot_frame = ttk.Frame(right)
        self.plot_frame.pack(fill="both", expand=True)
        self.info = tk.Text(right, height=12, wrap="word")
        self.info.pack(fill="x", pady=(6, 0))
        self.canvas = None
        self._scan()

    def _browse(self):
        chosen = filedialog.askdirectory(initialdir=self.base_var.get() or None)
        if chosen:
            self.base_var.set(chosen)
            self._scan()

    def _scan(self):
        self.samples = scan_samples(self.base_var.get())
        self.cache = {}
        self.listbox.delete(0, "end")
        for label, _path in self.samples:
            self.listbox.insert("end", label)
        self._redraw()

    def _selected(self):
        out = []
        for idx in self.listbox.curselection():
            label, path = self.samples[idx]
            if path not in self.cache:
                try:
                    self.cache[path] = parse_cv_csv(path)
                except Exception as exc:
                    self.cache[path] = exc
            out.append((label, self.cache[path]))
        return out

    @staticmethod
    def _float(var):
        try:
            return float(var.get())
        except (ValueError, AttributeError):
            return None

    def _redraw(self):
        selected = self._selected()
        vmin = self._float(self.vmin_var)
        vmax = self._float(self.vmax_var)
        area_cm2 = self._float(self.area_var)
        area_m2 = area_cm2 * 1e-4 if area_cm2 else None
        eps_r = self._float(self.eps_var)
        thick_nm = self._float(self.thick_var)

        from matplotlib.figure import Figure
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        fig = Figure(figsize=(7, 4.6), dpi=100)
        ax = fig.add_subplot(111)
        lines = []
        for label, results in selected:
            if isinstance(results, Exception):
                lines.append("{}: 読み込み失敗 {}".format(label, results))
                continue
            analysis = analyze_cv(results)
            thickness = (estimate_oxide_thickness(results, area_m2, eps_r)
                         if area_m2 and eps_r else {})
            eps_est = (estimate_eps_r_from_ellipsometry(
                analysis, area_m2, thick_nm) if area_m2 and thick_nm else {})
            lines.append("[{}]".format(label))
            for f in FREQ_LIST:
                if not self.freq_vars[f].get():
                    continue
                for direction in ("forward", "reverse"):
                    if not self.dir_vars[direction].get():
                        continue
                    pts = [(v, c) for v, c, _d, _g in results[f][direction]
                           if (vmin is None or v >= vmin)
                           and (vmax is None or v <= vmax)]
                    if pts:
                        ax.plot([p[0] for p in pts], [p[1] for p in pts],
                                label="{} {:g}Hz {}".format(label, f, direction),
                                linewidth=1.2)
                a = analysis.get(f) or {}
                parts = ["{:g}Hz".format(f)]
                if a.get("c_acc") is not None:
                    parts.append("C_acc={:.3g}F".format(a["c_acc"]))
                if a.get("c_min") is not None:
                    parts.append("C_min={:.3g}F".format(a["c_min"]))
                if a.get("v_mid_fwd") is not None:
                    parts.append("V_mid(f)={:.3f}V".format(a["v_mid_fwd"]))
                if a.get("v_mid_rev") is not None:
                    parts.append("V_mid(r)={:.3f}V".format(a["v_mid_rev"]))
                if a.get("hysteresis") is not None:
                    parts.append("hyst={:.3f}V".format(a["hysteresis"]))
                if f in thickness and thickness[f][0] is not None:
                    parts.append("t(eps_r={:g})={:.2f}nm".format(
                        eps_r, thickness[f][0]))
                if f in eps_est and eps_est[f] is not None:
                    parts.append("eps_r(t={:g}nm)={:.2f}".format(
                        thick_nm, eps_est[f]))
                lines.append("  " + " ".join(parts))
        ax.set_xlabel("Vg [V]")
        ax.set_ylabel("Cp [F]")
        ax.grid(True, alpha=0.3)
        if ax.get_legend_handles_labels()[0]:
            ax.legend(fontsize=7, loc="best")
        fig.tight_layout()
        if self.canvas is not None:
            self.canvas.get_tk_widget().destroy()
        self.canvas = FigureCanvasTkAgg(fig, master=self.plot_frame)
        self.canvas.draw()
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self.info.delete("1.0", "end")
        self.info.insert("1.0", "\n".join(lines) if lines else
                         "サンプルを選択してください。")


def main():
    if tk is None:
        raise SystemExit("tkinter が利用できない環境です。GUI を起動できません。")
    config_path = default_config_path()
    config, note = load_config(config_path)
    root = tk.Tk()
    App(root, config, config_path, config_note=note)
    root.mainloop()


if __name__ == "__main__":
    main()
