import tkinter as tk
from tkinter import ttk

from codex_backup_restore_tool import BackupRestoreApp
from codex_cross_machine_restore import CrossMachineRestoreApp
from localization import get_language, set_language, t


class OperationLauncher(tk.Tk):
    def __init__(self, language=None):
        super().__init__()
        self.geometry("520x260")
        self.resizable(False, False)
        self.next_screen = None
        self.language_var = tk.StringVar(value=language or get_language())

        frame = ttk.Frame(self, padding=22)
        frame.pack(fill=tk.BOTH, expand=True)

        self.title_label = ttk.Label(frame, font=("Segoe UI", 14, "bold"))
        self.title_label.pack(anchor=tk.W)
        self.desc_label = ttk.Label(frame, wraplength=460)
        self.desc_label.pack(anchor=tk.W, pady=(8, 18))

        language_row = ttk.Frame(frame)
        language_row.pack(fill=tk.X, pady=(0, 12))
        self.language_label = ttk.Label(language_row)
        self.language_label.pack(side=tk.LEFT)
        self.en_radio = ttk.Radiobutton(language_row, variable=self.language_var, value="en", command=self.update_language)
        self.en_radio.pack(side=tk.LEFT, padx=10)
        self.zh_radio = ttk.Radiobutton(language_row, variable=self.language_var, value="zh", command=self.update_language)
        self.zh_radio.pack(side=tk.LEFT)

        self.backup_button = ttk.Button(frame, command=self.open_backup_restore)
        self.backup_button.pack(fill=tk.X, pady=6)
        self.cross_restore_button = ttk.Button(frame, command=self.open_cross_machine_restore)
        self.cross_restore_button.pack(fill=tk.X, pady=6)
        self.exit_button = ttk.Button(frame, command=self.destroy)
        self.exit_button.pack(fill=tk.X, pady=(18, 0))
        self.update_language()

    def update_language(self):
        set_language(self.language_var.get())
        self.title(t("Codex Data Tool"))
        self.title_label.configure(text=t("Choose an operation"))
        self.desc_label.configure(text=t("Backup/restore protects local data; project-session merge reconciles project files and Codex sessions from another computer."))
        self.language_label.configure(text=t("Language"))
        self.en_radio.configure(text=t("English"))
        self.zh_radio.configure(text=t("Chinese"))
        self.backup_button.configure(text=t("Backup / One-click Restore"))
        self.cross_restore_button.configure(text=t("Project-session Merge / Cross-machine Restore"))
        self.exit_button.configure(text=t("Exit"))

    def open_backup_restore(self):
        set_language(self.language_var.get())
        self.next_screen = "backup_restore"
        self.destroy()

    def open_cross_machine_restore(self):
        set_language(self.language_var.get())
        self.next_screen = "cross_machine_restore"
        self.destroy()


def run_application():
    screen = "launcher"
    while screen:
        if screen == "launcher":
            app = OperationLauncher(get_language())
        elif screen == "backup_restore":
            app = BackupRestoreApp()
        elif screen == "cross_machine_restore":
            app = CrossMachineRestoreApp()
        else:
            break
        app.mainloop()
        screen = getattr(app, "next_screen", None)


if __name__ == "__main__":
    run_application()
