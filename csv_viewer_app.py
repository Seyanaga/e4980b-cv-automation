"""CSVビューワー単体アプリ。

測定アプリ (cv_automation_gui.py) の CsvViewer だけを起動する。
Release では CV_CSV_Viewer.exe として別途配布する。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from cv_automation_gui import CsvViewer, run_update_check, tk


def main():
    if tk is None:
        raise SystemExit("tkinter が利用できない環境です。GUI を起動できません。")
    root = tk.Tk()
    root.withdraw()
    viewer = CsvViewer(root, initial_dir=os.getcwd())
    viewer.win.protocol("WM_DELETE_WINDOW", root.destroy)
    run_update_check(viewer.win, "CV_CSV_Viewer.exe", root.destroy)
    root.mainloop()


if __name__ == "__main__":
    main()
