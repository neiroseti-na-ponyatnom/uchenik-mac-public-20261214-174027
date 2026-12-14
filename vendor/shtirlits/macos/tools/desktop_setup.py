"""Одно окно подключения Desktop. До кнопки подключения — только проверка пути.

Разведка: рабочий vhod_opentele.py использует Telegram Desktop/CreateNewSession.
Это новая оболочка того же механизма, не утверждение о точном прежнем интерфейсе.
"""
from __future__ import annotations

import os
from pathlib import Path
from analytics import Invalid


def standard_desktop_folder():
    """Вычисление стандартного пути; файлы ключей не открываются."""
    direct = Path.home() / 'Library' / 'Application Support' / 'Telegram Desktop' / 'tdata'
    return direct if direct.is_dir() else None


class DesktopSetup:
    def __init__(self, parent, *, candidate=None):
        import tkinter as tk
        from tkinter import ttk, filedialog
        self.tk, self.ttk, self.filedialog = tk, ttk, filedialog
        self.result = None
        self.window = tk.Toplevel(parent)
        self.window.title('Штирлиц — подключить мой Telegram')
        self.window.geometry('740x590'); self.window.minsize(680, 590)
        self.window.protocol('WM_DELETE_WINDOW', self.cancel)
        self.window.attributes('-topmost', True)
        self.folder = candidate if candidate is not None else standard_desktop_folder()
        self.password, self.passcode = tk.StringVar(), tk.StringVar()
        self.need_password, self.need_passcode = tk.BooleanVar(), tk.BooleanVar()
        self.frame = ttk.Frame(self.window, padding=24); self.frame.pack(fill='both', expand=True)
        ttk.Label(self.frame, text='Подключите свой Telegram', font=('Segoe UI', 20, 'bold')).pack(anchor='w', pady=(0, 14))
        self.status = ttk.Label(self.frame, wraplength=680, justify='left', font=('Segoe UI', 11))
        self.status.pack(anchor='w', pady=(0, 8))
        self.location = ttk.Label(self.frame, wraplength=680, foreground='#52605a')
        self.location.pack(anchor='w', pady=(0, 6))
        self.choose_button = ttk.Button(self.frame, text='Выбрать папку Telegram Desktop (не Telegram для macOS)', command=self.choose)
        self.choose_button.pack(anchor='w', pady=(0, 16))
        ttk.Label(self.frame, text='По кнопке ниже Штирлиц локально прочитает данные входа вашего Telegram Desktop и создаст через Telegram отдельное подключение. Регистрация приложения и ввод API-ключей не нужны.', wraplength=680, justify='left', font=('Segoe UI', 11)).pack(anchor='w', pady=(0, 12))
        ttk.Label(self.frame, text='Исходная папка не копируется и не меняется. Новая сессия хранится зашифрованной только на этом компьютере, вне передаваемого комплекта. Пароли не сохраняются.', wraplength=680, justify='left', font=('Segoe UI', 11)).pack(anchor='w', pady=(0, 12))
        self.password_toggle = ttk.Checkbutton(self.frame, text='У меня включён облачный пароль Telegram (двухэтапная защита)', variable=self.need_password, command=self.toggle_password)
        self.password_toggle.pack(anchor='w')
        self.password_entry = ttk.Entry(self.frame, textvariable=self.password, show='*', width=58)
        self.passcode_toggle = ttk.Checkbutton(self.frame, text='Telegram Desktop заблокирован локальным кодом', variable=self.need_passcode, command=self.toggle_passcode)
        self.passcode_toggle.pack(anchor='w', pady=(6, 0))
        self.passcode_entry = ttk.Entry(self.frame, textvariable=self.passcode, show='*', width=58)
        ttk.Label(self.frame, text='Подключение не разрешает чтение каналов и переписок. Сессия технически имеет широкие права. Отозвать её можно в Telegram → Настройки → Устройства.', wraplength=680, justify='left', font=('Segoe UI', 10)).pack(anchor='w', pady=(14, 8))
        self.error = ttk.Label(self.frame, wraplength=680, foreground='#9b2222')
        self.error.pack(anchor='w')
        nav = ttk.Frame(self.frame); nav.pack(side='bottom', fill='x', pady=(14, 0))
        self.cancel_button = ttk.Button(nav, text='Не подключать', command=self.cancel); self.cancel_button.pack(side='left')
        self.connect_button = ttk.Button(nav, text='Подключить мой Telegram', command=self.accept); self.connect_button.pack(side='right')
        self.refresh_location()

    def refresh_location(self):
        exists = self.folder is not None and self.folder.is_dir()
        self.status.configure(text='Telegram Desktop найден на этом компьютере.' if exists else 'Telegram Desktop не найден в стандартном месте. Сначала установите приложение и войдите в свой аккаунт либо укажите, где оно находится.')
        self.location.configure(text='Источник: ' + str(self.folder) if exists else 'Данные входа ещё не открывались.')
        self.connect_button.configure(state='normal' if exists else 'disabled')

    def choose(self):
        selected = self.filedialog.askdirectory(title='Укажите папку вашего Telegram Desktop', mustexist=True, parent=self.window)
        if selected:
            path = Path(selected)
            self.folder = path if path.name.casefold() == 'tdata' else path / 'tdata'
            self.refresh_location()

    def toggle_password(self):
        self.window.geometry('740x720' if self.need_password.get() or self.need_passcode.get() else '740x590')
        if self.need_password.get(): self.password_entry.pack(after=self.password_toggle, anchor='w', fill='x', pady=(6, 8))
        else:
            self.password_entry.pack_forget(); self.password.set('')

    def toggle_passcode(self):
        self.window.geometry('740x720' if self.need_password.get() or self.need_passcode.get() else '740x590')
        if self.need_passcode.get(): self.passcode_entry.pack(after=self.passcode_toggle, anchor='w', fill='x', pady=(6, 8))
        else:
            self.passcode_entry.pack_forget(); self.passcode.set('')

    def accept(self):
        from desktop_login import selected_folder
        try:
            folder = selected_folder(self.folder)
            if self.need_password.get() and not self.password.get(): raise Invalid('Введите облачный пароль в скрытое поле или снимите соответствующую отметку.')
            if self.need_passcode.get() and not self.passcode.get(): raise Invalid('Введите локальный код в скрытое поле или снимите соответствующую отметку.')
        except Invalid as exc:
            self.error.configure(text=str(exc)); return
        self.result = {'folder': folder, 'password': self.password.get() if self.need_password.get() else None,
                       'passcode': self.passcode.get() if self.need_passcode.get() else None}
        self.password.set(''); self.passcode.set('')
        self.window.destroy()

    def cancel(self):
        self.result = None
        self.password.set(''); self.passcode.set('')
        self.window.destroy()

    def run(self):
        self.window.wait_visibility(); self.window.lift(); self.window.focus_force()
        # Поднимаем при открытии, но не удерживаем поверх Telegram, если туда нужно перейти.
        self.window.after(500, lambda: self.window.attributes('-topmost', False))
        self.window.grab_set(); self.window.wait_window()
        if self.result is None: raise Invalid('Подключение отменено. Данные Telegram Desktop не открывались.')
        return self.result
