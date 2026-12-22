"""
E4980B C-V / G-V 自動掃引 + レポート生成スクリプト
- LAN (socket 5025) を想定（IPは起動時に入力可）
- 周波数: 1e6, 1e5, 1e4, 1e3 Hz (4種類)
- 掃引点数: 入力した範囲を 201 分割 (incl. both ends)
- 各周波数で順方向 (Vstart -> Vend) と逆方向 (Vend -> Vstart) を実施 -> 合計 8 スイープ
- 測定は CPD (C_p, D) を取得し、G = ω * C * D (並列モデル) を計算
- 結果: CSV 保存、C-V（全8スイープ重ね描き）、G-V（全8スイープ重ね描き）、PDFレポート出力
"""

import socket, time, csv, math, os
import tkinter as tk
from tkinter import ttk, messagebox

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages
from datetime import datetime

def collect_settings_gui():
    root = tk.Tk()
    root.title("E4980B 自動 C-V/G-V 測定")
    root.resizable(False, False)

    form = ttk.Frame(root, padding=16)
    form.grid(row=0, column=0, sticky="nsew")

    ttk.Label(form, text="E4980B 自動 C-V/G-V 測定", font=("Segoe UI", 12, "bold")).grid(
        row=0, column=0, columnspan=2, sticky="w", pady=(0, 12)
    )

    fields = {
        "ip": tk.StringVar(value="192.168.1.101"),
        "port": tk.StringVar(value="5025"),
        "device_name": tk.StringVar(value="unknown_device"),
        "vstart": tk.StringVar(value="-3.0"),
        "vend": tk.StringVar(value="3.0"),
        "area": tk.StringVar(value=""),
        "area_unit": tk.StringVar(value="cm2"),
        "vac": tk.StringVar(value="0.05"),
        "eps_r": tk.StringVar(value="3.9"),
    }
    mock_mode_var = tk.BooleanVar(value=False)

    labels = [
        ("E4980B IP", "ip"),
        ("Port", "port"),
        ("Device name", "device_name"),
        ("Vstart [V]", "vstart"),
        ("Vend [V]", "vend"),
        ("Gate area", "area"),
        ("Area unit", "area_unit"),
        ("AC amplitude [Vrms]", "vac"),
        ("Oxide εr", "eps_r"),
    ]

    widgets = {}
    for row, (label_text, key) in enumerate(labels, start=1):
        ttk.Label(form, text=label_text).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=4)
        if key == "area_unit":
            widget = ttk.Combobox(
                form,
                textvariable=fields[key],
                values=("mm2", "cm2", "m2"),
                state="readonly",
                width=20,
            )
        else:
            widget = ttk.Entry(form, textvariable=fields[key], width=24)
        widget.grid(row=row, column=1, sticky="ew", pady=4)
        widgets[key] = widget

    ttk.Label(
        form,
        text="面積は空欄なら省略できます。開始を押すと測定を実行します。",
        foreground="#555555",
    ).grid(row=10, column=0, columnspan=2, sticky="w", pady=(8, 6))

    ttk.Checkbutton(
        form,
        text="モックモードで実行する（実機に接続しない）",
        variable=mock_mode_var,
    ).grid(row=11, column=0, columnspan=2, sticky="w", pady=(0, 6))

    status_var = tk.StringVar(value="必要事項を入力してください。")
    ttk.Label(form, textvariable=status_var).grid(row=12, column=0, columnspan=2, sticky="w", pady=(0, 10))

    settings = {}

    def submit():
        try:
            ip_value = fields["ip"].get().strip()
            if not ip_value:
                raise ValueError("IP アドレスを入力してください。")

            port_value = int(fields["port"].get().strip())
            device_name_value = fields["device_name"].get().strip() or "unknown_device"
            vstart_value = float(fields["vstart"].get().strip())
            vend_value = float(fields["vend"].get().strip())
            area_text = fields["area"].get().strip()
            area_value = float(area_text) if area_text else None
            area_unit_value = fields["area_unit"].get().strip().lower() or "mm2"
            vac_value = float(fields["vac"].get().strip())
            eps_r_value = float(fields["eps_r"].get().strip())
        except ValueError as exc:
            messagebox.showerror("入力エラー", str(exc), parent=root)
            return

        settings.update(
            {
                "ip": ip_value,
                "port": port_value,
                "device_name": device_name_value,
                "Vstart": vstart_value,
                "Vend": vend_value,
                "area_val": area_value,
                "area_unit": area_unit_value,
                "vac": vac_value,
                "eps_r": eps_r_value,
                "mock_mode": mock_mode_var.get(),
            }
        )
        root.destroy()

    def cancel():
        settings.clear()
        root.destroy()

    button_frame = ttk.Frame(form)
    button_frame.grid(row=13, column=0, columnspan=2, sticky="e", pady=(4, 0))
    ttk.Button(button_frame, text="キャンセル", command=cancel).grid(row=0, column=0, padx=(0, 8))
    ttk.Button(button_frame, text="開始", command=submit).grid(row=0, column=1)

    root.protocol("WM_DELETE_WINDOW", cancel)
    root.bind("<Return>", lambda event: submit())
    widgets["ip"].focus_set()
    root.mainloop()

    if not settings:
        raise SystemExit("入力がキャンセルされました。")

    return settings


settings = collect_settings_gui()
print("E4980B 自動 C-V/G-V 測定スクリプト")

ip = settings["ip"]
port = settings["port"]
device_name = settings["device_name"]
Vstart = settings["Vstart"]
Vend = settings["Vend"]
area_val = settings["area_val"]
area_unit = settings["area_unit"]
vac = settings["vac"]
eps_r = settings["eps_r"]
mock_mode = settings["mock_mode"]

# ステップは 201 分割
n_points = 201
step = (Vend - Vstart) / (n_points - 1)

# 周波数リスト（Hz）
freq_list = [1e6, 1e5, 1e4, 1e3]   # 1MHz, 100k, 10k, 1k

# 出力ファイル名ベース
time_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
out_dir = f"cvgv_report_{device_name}_{time_tag}"
os.makedirs(out_dir, exist_ok=True)
csv_file = os.path.join(out_dir, f"{device_name}_multifreq_cv_{time_tag}.csv")
png_cv = os.path.join(out_dir, f"{device_name}_CV_all_{time_tag}.png")
png_gv = os.path.join(out_dir, f"{device_name}_GV_all_{time_tag}.png")
pdf_report = os.path.join(out_dir, f"{device_name}_report_{time_tag}.pdf")

print("\n設定まとめ:")
print(f"  Vstart = {Vstart} V, Vend = {Vend} V, points = {n_points}, step = {step:.6f} V")
print(f"  freqs = {freq_list} Hz")
print(f"  AC amplitude = {vac} V rms")
print(f"  area = {area_val} {area_unit if area_val is not None else ''}")
print(f"  mock mode = {mock_mode}")
print(f"  output dir = {out_dir}")
print("測定を開始します。")

# ------------------ ヘルパー関数 ------------------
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
    return data.decode().strip()

# 面積を SI (m^2) に変換する関数
def area_to_m2(val, unit):
    if val is None:
        return None
    unit = unit.lower()
    if unit == "mm2":
        return val * 1e-6
    if unit == "cm2":
        return val * 1e-4
    if unit == "m2":
        return val
    # try suffixes
    if unit.endswith("mm2"):
        return val * 1e-6
    if unit.endswith("cm2"):
        return val * 1e-4
    return val  # assume m^2

# ------------------ 測定ループ ------------------
# スイープ配列（順と逆）
voltages_forward = [round(Vstart + i*step, 9) for i in range(n_points)]
voltages_reverse = list(reversed(voltages_forward))

def mock_measurement_value(v, freq, direction_factor):
    center = 0.0
    sigma = max(abs(Vend - Vstart) / 6.0, 0.5)
    base_c = 1.2e-9 + (freq / 1e6) * 1.0e-10
    peak = 2.8e-9 * math.exp(-((v - center) ** 2) / (2.0 * sigma * sigma))
    slope = 1.5e-10 * (v - center) * direction_factor
    C = max(base_c + peak + slope, 1e-12)
    D = 0.008 + 0.002 * math.cos(v * 1.2 + freq / 1e6) + 0.001 * direction_factor
    G = (2.0 * math.pi * freq) * C * D
    return C, D, G

# 結果格納: dict[freq][direction] = list of (V, C[F], D, G[S])
results = {}
for f in freq_list:
    results[f] = {"forward": [], "reverse": []}

try:
    if mock_mode:
        print("モックモード: 実機には接続せず、擬似データを生成します。")
        for f in freq_list:
            omega = 2.0 * math.pi * f
            print(f"\n=== freq = {f} Hz ===")

            for V in voltages_forward:
                C, D, G = mock_measurement_value(V, f, direction_factor=1.0)
                results[f]["forward"].append((V, C, D, G))
                print(f"f={f:.0f}Hz F V={V:.4f} C={C:.3e} D={D:.3e} G={G:.3e}")

            for V in voltages_reverse:
                C, D, G = mock_measurement_value(V, f, direction_factor=-1.0)
                results[f]["reverse"].append((V, C, D, G))
                print(f"f={f:.0f}Hz R V={V:.4f} C={C:.3e} D={D:.3e} G={G:.3e}")
    else:
        with socket.create_connection((ip, port), timeout=10) as s:
            # IDN
            scpi_send(s, "*IDN?")
            idn = scpi_recv_line(s)
            print("Instrument IDN:", idn)

            # 共通初期設定
            scpi_send(s, ":FUNC:IMP:TYPE CPD")    # Cp, D (parallel)
            scpi_send(s, f":VOLT {vac}")         # AC amplitude (Vrms)
            scpi_send(s, ":FUNC:RANG:AUTO ON")
            scpi_send(s, ":APER MED")             # 適宜変更可
            scpi_send(s, ":BIAS:STATE ON")        # 内部バイアス有効
            scpi_send(s, ":INIT:CONT OFF")        # single trigger モード
            scpi_send(s, ":ABOR")

            # 周波数ループ
            for f in freq_list:
                scpi_send(s, f":FREQ {f}")
                omega = 2.0 * math.pi * f
                print(f"\n=== freq = {f} Hz ===")

                # ----- forward sweep -----
                for V in voltages_forward:
                    scpi_send(s, f":BIAS:VOLT {V}")
                    time.sleep(0.02)  # 安定待ち（必要に応じ延長）

                    scpi_send(s, ":ABOR")
                    scpi_send(s, ":INIT")
                    scpi_send(s, "*TRG")

                    scpi_send(s, ":FETC?")
                    raw = scpi_recv_line(s)
                    # 期待形: "Cp,D"  例 "1.234E-09,0.0123"
                    try:
                        parts = raw.split(",")
                        C = float(parts[0])
                        D = float(parts[1]) if len(parts) > 1 else 0.0
                    except Exception as e:
                        print("Parse error for data:", raw, "->", e)
                        C = float("nan"); D = float("nan")
                    G = omega * C * D  # 並列伝導度推定
                    results[f]["forward"].append((V, C, D, G))
                    print(f"f={f:.0f}Hz F V={V:.4f} C={C:.3e} D={D:.3e} G={G:.3e}")

                # ----- reverse sweep -----
                for V in voltages_reverse:
                    scpi_send(s, f":BIAS:VOLT {V}")
                    time.sleep(0.02)

                    scpi_send(s, ":ABOR")
                    scpi_send(s, ":INIT")
                    scpi_send(s, "*TRG")

                    scpi_send(s, ":FETC?")
                    raw = scpi_recv_line(s)
                    try:
                        parts = raw.split(",")
                        C = float(parts[0])
                        D = float(parts[1]) if len(parts) > 1 else 0.0
                    except Exception as e:
                        print("Parse error for data:", raw, "->", e)
                        C = float("nan"); D = float("nan")
                    G = omega * C * D
                    results[f]["reverse"].append((V, C, D, G))
                    print(f"f={f:.0f}Hz R V={V:.4f} C={C:.3e} D={D:.3e} G={G:.3e}")

            # BIAS OFF
            scpi_send(s, ":BIAS:VOLT 0")
            scpi_send(s, ":BIAS:STATE OFF")
            print("\n測定終了。BIASをOFFにしました。")

except Exception as e:
    print("通信/測定中にエラー:", e)
    raise

# ------------------ CSV 保存 ------------------
# CSV columns: Vg, C_1MHz_F, G_1MHz_F, ..., C_1k_R, G_1k_R
header = ["Vg"]
for f in freq_list:
    header += [f"C_{int(f)}Hz_forward[F]", f"G_{int(f)}Hz_forward[S]"]
for f in freq_list:
    header += [f"C_{int(f)}Hz_reverse[F]", f"G_{int(f)}Hz_reverse[S]"]

# --- reverse を電圧昇順に揃える（ここが修正点） ---
results_reverse_sorted = {}
for f in freq_list:
    results_reverse_sorted[f] = sorted(
        results[f]["reverse"], key=lambda x: x[0]
    )

with open(csv_file, "w", newline="") as cf:
    writer = csv.writer(cf)
    writer.writerow(["Device"] + [device_name])
    writer.writerow(["Timestamp"] + [time_tag])
    writer.writerow(["Settings", f"Vstart={Vstart}, Vend={Vend}, points={n_points}, vac={vac}V, eps_r={eps_r}"])
    writer.writerow([])
    writer.writerow(header)

    for i in range(n_points):
        row = [voltages_forward[i]]

        for f in freq_list:
            V, C, D, G = results[f]["forward"][i]
            row += [C, G]

        for f in freq_list:
            V, C, D, G = results_reverse_sorted[f][i]
            row += [C, G]

        writer.writerow(row)

print("CSV saved:", csv_file)

# ------------------ プロット（C-V 全8スイープ同一図） ------------------
plt.figure(figsize=(8,5))
styles = ["-", "--", "-.", ":"]
colors = ["C0","C1","C2","C3"]
labels = []
for idx, f in enumerate(freq_list):
    # forward
    Vs = [t[0] for t in results[f]["forward"]]
    Cs = [t[1] for t in results[f]["forward"]]
    plt.plot(Vs, Cs, linestyle=styles[0], color=colors[idx], label=f"{int(f)}Hz forward")
    # reverse
    Vs = [t[0] for t in results[f]["reverse"]]
    Cs = [t[1] for t in results[f]["reverse"]]
    plt.plot(Vs, Cs, linestyle=styles[1], color=colors[idx], label=f"{int(f)}Hz reverse")

plt.xlabel("Gate Bias Vg [V]")
plt.ylabel("Cp [F]")
plt.title(f"C-V (all 8 sweeps) - {device_name}")
plt.legend(fontsize="small")
plt.grid(True)
plt.tight_layout()
plt.savefig(png_cv, dpi=300)
plt.close()
print("Saved C-V plot:", png_cv)

# ------------------ プロット（G-V 全8スイープ同一図） ------------------
plt.figure(figsize=(8,5))
for idx, f in enumerate(freq_list):
    Vs = [t[0] for t in results[f]["forward"]]
    Gs = [t[3] for t in results[f]["forward"]]
    plt.plot(Vs, Gs, linestyle=styles[0], color=colors[idx], label=f"{int(f)}Hz forward")
    Vs = [t[0] for t in results[f]["reverse"]]
    Gs = [t[3] for t in results[f]["reverse"]]
    plt.plot(Vs, Gs, linestyle=styles[1], color=colors[idx], label=f"{int(f)}Hz reverse")

plt.xlabel("Gate Bias Vg [V]")
plt.ylabel("Gp [S]")
plt.title(f"G-V (all 8 sweeps) - {device_name}")
plt.legend(fontsize="small")
plt.grid(True)
plt.tight_layout()
plt.savefig(png_gv, dpi=300)
plt.close()
print("Saved G-V plot:", png_gv)

# ------------------ 酸化膜厚計算 (並列板モデル) ------------------
# 使用法: t = eps0 * eps_r * A / C
eps0 = 8.8541878128e-12  # F/m
area_m2 = area_to_m2(area_val, area_unit) if area_val is not None else None
# 単純に最大Cp（絶縁膜容量近似：蓄積時の最大値）を各周波数で選び、平均値で厚さ推定
t_calc = {}
if area_m2 is not None:
    for f in freq_list:
        # forward の最大 C と reverse の最大 C の平均を取る（簡易）
        Cs_forward = [t[1] for t in results[f]["forward"] if not math.isnan(t[1])]
        Cs_reverse = [t[1] for t in results[f]["reverse"] if not math.isnan(t[1])]
        allCs = Cs_forward + Cs_reverse
        if len(allCs) == 0:
            t_calc[f] = float("nan")
            continue
        Cmax = max(allCs)
        if Cmax <= 0:
            t_calc[f] = float("nan")
            continue
        tox = eps0 * eps_r * area_m2 / Cmax  # [m]
        t_calc[f] = tox * 1e9  # nm

# ------------------ PDF レポート生成 ------------------
with PdfPages(pdf_report) as pdf:
    # ページ1: タイトルと条件
    plt.figure(figsize=(8.27, 11.69))  # A4縦（インチ換算）
    plt.axis('off')
    text_lines = [
        f"Device: {device_name}",
        f"Timestamp: {time_tag}",
        "",
        "Measurement settings:",
        f"  Sweep: {Vstart} V -> {Vend} V (points = {n_points}, step = {step:.6f} V)",
        f"  Frequencies: {', '.join([str(int(f))+'Hz' for f in freq_list])}",
        f"  AC amplitude: {vac} V rms",
        f"  Aperture: MED (change in script if desired)",
        f"  Bias: internal (Option 001) used",
        "",
        f"  Area input: {area_val} {area_unit}",
        f"  eps_r used: {eps_r}",
        "",
        "Notes:",
        "  - C from :FETC? (Cp) and D from :FETC? (dissipation).",
        "  - Gp estimated as G = 2π f C D (parallel model).",
    ]
    plt.text(0.02, 0.98, "\n".join(text_lines), va='top', fontsize=10, family='monospace')
    pdf.savefig()
    plt.close()

    # ページ2: C-V図
    img = plt.imread(png_cv)
    plt.figure(figsize=(8.27, 11.69))
    plt.imshow(img); plt.axis('off')
    pdf.savefig()
    plt.close()

    # ページ3: G-V図
    img = plt.imread(png_gv)
    plt.figure(figsize=(8.27, 11.69))
    plt.imshow(img); plt.axis('off')
    pdf.savefig()
    plt.close()

    # ページ4: Oxide thickness table
    plt.figure(figsize=(8.27, 11.69))
    plt.axis('off')
    lines = ["Estimated oxide thickness (parallel-plate approximation):", ""]
    if area_m2 is None:
        lines.append("Gate area not provided or invalid -> thickness not calculated.")
    else:
        for f in freq_list:
            tnm = t_calc.get(f, float("nan"))
            lines.append(f"  freq {int(f)} Hz : t_ox ≈ {tnm:.3f} nm (from Cmax at this freq)")
    plt.text(0.02, 0.98, "\n".join(lines), va='top', fontsize=10, family='monospace')
    pdf.savefig()
    plt.close()

print("PDF report saved:", pdf_report)
if hasattr(os, "startfile"):
    try:
        os.startfile(pdf_report)
        print("PDFを既定のビューアーで開きました:", pdf_report)
    except OSError as e:
        print("PDFの自動起動に失敗しました:", e)
print("すべて完了しました。")
