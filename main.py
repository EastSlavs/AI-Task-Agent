"""Entry point for source mode, the .venv launcher and PyInstaller."""
from pathlib import Path
import os
import tkinter as tk
from tkinter import messagebox

from ops_agent.app import DesktopApp,application_folder


def instance_lock(directory):
    directory.mkdir(parents=True,exist_ok=True)
    handle=(directory/"instance.lock").open("a+b")
    try:
        if handle.seek(0,2)==0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name=="nt":
            import msvcrt
            msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        return handle
    except OSError:
        handle.close()
        raise RuntimeError("AI 智能体已在运行，或数据目录不可写。")


def main():
    root=tk.Tk()
    lock=None
    try:
        data=application_folder()/"data"
        lock=instance_lock(data)
        DesktopApp(root,data)
        root.mainloop()
    except Exception as exc:
        try:
            messagebox.showerror("AI 智能体",str(exc),parent=root)
            root.destroy()
        except tk.TclError:
            pass
    finally:
        if lock is not None:
            lock.close()


if __name__=="__main__":
    main()

