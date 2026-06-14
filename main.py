import os
import sys
import time
import queue
import shutil
import signal
import psutil
import threading
import subprocess
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

APP_TITLE = "Video Compressor"
DVD_MB = 4480
CD_MB = 700
MIN_VIDEO_KBPS = 120
MAX_MP4_WIDTH = 1280
TARGET_OVERSHOOT_MB = 1.0


def resource_path(*parts):
    if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
        base = Path(sys._MEIPASS)
    else:
        base = Path(__file__).resolve().parent
    return str(base.joinpath(*parts))


def find_binary(name):
    candidates = [
        resource_path('codecs', name),
        resource_path('ffmpeg', name),
        resource_path(name),
        shutil.which(Path(name).stem),
        shutil.which(name),
    ]
    for c in candidates:
        if c and Path(c).exists():
            return str(Path(c))
    return None


def format_seconds(sec):
    sec = max(0, int(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def safe_float(v, default=0.0):
    try:
        return float(v)
    except Exception:
        return default


def run_capture(cmd):
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or 'Command failed')
    return result.stdout.strip()


def probe_media(ffprobe, input_file):
    cmd = [
        ffprobe, '-v', 'error',
        '-select_streams', 'v:0',
        '-show_entries', 'stream=width,height:format=duration,size,bit_rate',
        '-of', 'default=noprint_wrappers=1',
        input_file
    ]
    out = run_capture(cmd)
    data = {}
    for line in out.splitlines():
        if '=' in line:
            k, v = line.split('=', 1)
            data[k.strip()] = v.strip()
    return {
        'width': int(float(data.get('width', 0) or 0)),
        'height': int(float(data.get('height', 0) or 0)),
        'duration': safe_float(data.get('duration', 0)),
        'size_bytes': int(float(data.get('size', 0) or 0)),
        'bit_rate': safe_float(data.get('bit_rate', 0)),
    }


def compute_bitrates(target_mb, duration_sec):
    target_bits = target_mb * 1024 * 1024 * 8
    total_kbps = target_bits / duration_sec / 1000
    if total_kbps >= 2500:
        audio_kbps = 160
    elif total_kbps >= 1200:
        audio_kbps = 128
    else:
        audio_kbps = 96
    mux_overhead_kbps = 12
    video_kbps = max(MIN_VIDEO_KBPS, int(total_kbps - audio_kbps - mux_overhead_kbps))
    return video_kbps, audio_kbps, total_kbps


def get_recommended_threads():
    cores = os.cpu_count() or 4
    return max(2, min(8, cores))


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self._fit_to_screen(default_w=1120, default_h=860, min_w=960, min_h=700)

        exe_ffmpeg = 'ffmpeg.exe' if os.name == 'nt' else 'ffmpeg'
        exe_ffprobe = 'ffprobe.exe' if os.name == 'nt' else 'ffprobe'
        self.ffmpeg = find_binary(exe_ffmpeg)
        self.ffprobe = find_binary(exe_ffprobe)
        self.worker = None
        self.proc = None
        self.stop_requested = False
        self.msg_queue = queue.Queue()
        self.start_time = None
        self.duration = 0.0

        self.input_files = []
        self.current_file_index = 0
        self.total_files = 0
        self.output_dir_var = tk.StringVar(value=self.get_default_videos_dir())
        self.output_name_var = tk.StringVar()
        self.target_size_var = tk.StringVar(value='Custom MB')
        self.custom_size_var = tk.StringVar(value='700')
        self.source_size_var = tk.StringVar(value='Файлов не выбрано')
        self.format_var = tk.StringVar(value='mp4')
        self.compress_mode_var = tk.StringVar(value='1pass')
        self.status_var = tk.StringVar(value='Выберите видео и параметры.')
        self.progress_var = tk.DoubleVar(value=0)
        self.cpu_var = tk.StringVar(value='CPU: 0%')
        self.ram_var = tk.StringVar(value='RAM: 0%')
        self.eta_var = tk.StringVar(value='ETA: --:--')
        self.details_var = tk.StringVar(value='')
        self.speed_mode_var = tk.StringVar(value='fast')
        self.threads_var = tk.StringVar(value=str(get_recommended_threads()))

        self._build_ui()
        self.after(250, self._poll_queue)
        self.after(800, self._update_system_usage)
        self.protocol('WM_DELETE_WINDOW', self.on_close)

    def _fit_to_screen(self, default_w=1120, default_h=860, min_w=960, min_h=700):
        self.update_idletasks()
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        margin_w = 40
        margin_h = 80
        width = min(default_w, max(min_w, sw - margin_w))
        height = min(default_h, max(min_h, sh - margin_h))
        x = max(0, (sw - width) // 2)
        y = max(0, (sh - height) // 2)
        self.geometry(f'{width}x{height}+{x}+{y}')
        self.minsize(min(min_w, sw), min(min_h, sh))

    def get_default_videos_dir(self):
        home = Path.home()
        if os.name == 'nt':
            videos = home / 'Videos'
            if videos.exists():
                return str(videos)
        return str(home)

    def _build_ui(self):
        pad = {'padx': 10, 'pady': 5}

        main = ttk.Frame(self)
        main.pack(fill='both', expand=True)

        header = ttk.Frame(main)
        header.pack(fill='x', padx=10, pady=(8, 4))
        ttk.Label(header, text='Конвертация и сжатие видео', font=('Segoe UI', 14, 'bold')).pack(anchor='w')

        form = ttk.LabelFrame(main, text='Параметры')
        form.pack(fill='x', padx=10, pady=4)

        ttk.Label(form, text='Входные файлы').grid(row=0, column=0, sticky='nw', **pad)
        files_frame = ttk.Frame(form)
        files_frame.grid(row=0, column=1, sticky='ew', **pad)
        files_frame.columnconfigure(0, weight=1)
        self.files_list = tk.Listbox(files_frame, height=4, activestyle='none')
        files_scroll = ttk.Scrollbar(files_frame, orient='vertical', command=self.files_list.yview)
        self.files_list.configure(yscrollcommand=files_scroll.set)
        self.files_list.grid(row=0, column=0, sticky='ew')
        files_scroll.grid(row=0, column=1, sticky='ns')
        files_btns = ttk.Frame(form)
        files_btns.grid(row=0, column=2, sticky='nw', **pad)
        ttk.Button(files_btns, text='Добавить', command=self.choose_input).pack(fill='x')
        ttk.Button(files_btns, text='Убрать', command=self.remove_selected_inputs).pack(fill='x', pady=(6, 0))
        ttk.Button(files_btns, text='Очистить', command=self.clear_inputs).pack(fill='x', pady=(6, 0))

        ttk.Label(form, text='Папка сохранения').grid(row=1, column=0, sticky='w', **pad)
        ttk.Entry(form, textvariable=self.output_dir_var).grid(row=1, column=1, sticky='ew', **pad)
        ttk.Button(form, text='Выбрать', command=self.choose_output_dir).grid(row=1, column=2, sticky='w', **pad)

        ttk.Label(form, text='Имя выходного файла').grid(row=2, column=0, sticky='w', **pad)
        ttk.Entry(form, textvariable=self.output_name_var).grid(row=2, column=1, sticky='ew', **pad)
        ttk.Label(
            form,
            text='(для одного файла; для нескольких имена создаются автоматически)',
            wraplength=180,
            justify='left',
            foreground='gray'
        ).grid(row=2, column=2, sticky='w', **pad)

        ttk.Label(form, text='Формат').grid(row=3, column=0, sticky='w', **pad)
        fmt = ttk.Frame(form)
        fmt.grid(row=3, column=1, sticky='w', **pad)
        ttk.Radiobutton(fmt, text='MP4 H.264/AAC', value='mp4', variable=self.format_var).pack(side='left', padx=(0, 10))
        ttk.Radiobutton(fmt, text='AVI MPEG-4/MP3', value='avi', variable=self.format_var).pack(side='left', padx=(0, 10))
        ttk.Radiobutton(fmt, text='MPEG-2 для DVD', value='dvd', variable=self.format_var).pack(side='left')

        ttk.Label(form, text='Режим сжатия').grid(row=4, column=0, sticky='nw', **pad)
        cmode = ttk.Frame(form)
        cmode.grid(row=4, column=1, columnspan=2, sticky='ew', **pad)
        ttk.Radiobutton(
            cmode,
            text='Быстрое (возможны отклонения от желаемого размера)',
            value='1pass',
            variable=self.compress_mode_var
        ).pack(side='top', anchor='w')
        ttk.Radiobutton(
            cmode,
            text='Долгое (минимальные отклонения от желаемого размера)',
            value='2pass',
            variable=self.compress_mode_var
        ).pack(side='top', anchor='w', pady=(4, 0))

        ttk.Label(form, text='Желаемый размер').grid(row=5, column=0, sticky='w', **pad)
        sizes = ttk.Frame(form)
        sizes.grid(row=5, column=1, columnspan=2, sticky='ew', **pad)
        ttk.Combobox(
            sizes,
            textvariable=self.target_size_var,
            state='readonly',
            width=14,
            values=['Custom MB', 'CD 700 MB', 'DVD 4.38 GB']
        ).pack(side='left')
        ttk.Entry(sizes, textvariable=self.custom_size_var, width=10).pack(side='left', padx=(10, 0))
        ttk.Label(sizes, text='для Custom MB').pack(side='left', padx=(8, 14))

        ttk.Label(
            form,
            textvariable=self.source_size_var,
            wraplength=820,
            justify='left'
        ).grid(row=6, column=1, columnspan=2, sticky='w', padx=10, pady=(0, 5))

        ttk.Label(form, text='Скорость сжатия').grid(row=7, column=0, sticky='w', **pad)
        speed = ttk.Frame(form)
        speed.grid(row=7, column=1, columnspan=2, sticky='ew', **pad)
        ttk.Radiobutton(speed, text='Быстро', value='fast', variable=self.speed_mode_var).pack(side='left', padx=(0, 10))
        ttk.Radiobutton(speed, text='Баланс', value='balanced', variable=self.speed_mode_var).pack(side='left', padx=(0, 10))
        ttk.Radiobutton(speed, text='Качество', value='quality', variable=self.speed_mode_var).pack(side='left', padx=(0, 14))
        ttk.Label(speed, text='Потоки CPU').pack(side='left')
        ttk.Entry(speed, textvariable=self.threads_var, width=6).pack(side='left', padx=(8, 0))

        form.columnconfigure(1, weight=1)

        top_controls = ttk.Frame(main)
        top_controls.pack(fill='x', padx=10, pady=4)

        actions = ttk.Frame(top_controls)
        actions.pack(side='left', anchor='w')

        ttk.Button(actions, text='Старт', command=self.start_conversion).pack(side='left')
        ttk.Button(actions, text='Стоп', command=self.stop_conversion).pack(side='left', padx=8)
        ttk.Button(actions, text='Копировать лог', command=self.copy_logs).pack(side='left', padx=8)

        sysbox = ttk.LabelFrame(top_controls, text='Системная загрузка')
        sysbox.pack(side='right', anchor='e')

        ttk.Label(
            sysbox,
            textvariable=self.cpu_var,
            font=('Segoe UI', 10, 'bold')
        ).pack(side='left', padx=(10, 8), pady=8)

        ttk.Label(
            sysbox,
            textvariable=self.ram_var,
            font=('Segoe UI', 10, 'bold')
        ).pack(side='left', padx=(0, 10), pady=8)

        prog = ttk.LabelFrame(main, text='Прогресс')
        prog.pack(fill='x', padx=10, pady=4)
        ttk.Progressbar(prog, variable=self.progress_var, maximum=100).pack(fill='x', padx=10, pady=(10, 6))
        ttk.Label(prog, textvariable=self.status_var).pack(anchor='w', padx=10)
        ttk.Label(prog, textvariable=self.details_var).pack(anchor='w', padx=10, pady=(2, 4))
        ttk.Label(prog, textvariable=self.eta_var).pack(anchor='w', padx=10, pady=(0, 10))

        middle = ttk.Frame(main)
        middle.pack(fill='both', expand=True, padx=10, pady=4)
        middle.columnconfigure(0, weight=1)
        middle.columnconfigure(1, weight=1)
        middle.rowconfigure(0, weight=1)

        notes = ttk.LabelFrame(middle, text='Описание режимов')
        notes.grid(row=0, column=0, sticky='nsew', padx=(0, 5))
        notes.rowconfigure(0, weight=1)
        notes.columnconfigure(0, weight=1)

        notes_text = tk.Text(notes, wrap='word', height=10)
        notes_scroll = ttk.Scrollbar(notes, orient='vertical', command=notes_text.yview)
        notes_text.configure(yscrollcommand=notes_scroll.set)
        notes_text.grid(row=0, column=0, sticky='nsew', padx=(10, 0), pady=10)
        notes_scroll.grid(row=0, column=1, sticky='ns', padx=(0, 10), pady=10)

        notes_text.insert(
            '1.0',
            'Быстрое сжатие (1-pass) — один проход. Быстрее, но менее точно попадает в заданный размер.\n\n'
            'Точное сжатие (2-pass) — два прохода. Медленнее, но точнее попадает в желаемый размер, потому что первый проход собирает статистику, а второй кодирует по ней.\n\n'
            'Быстро → preset=faster\n'
            'Кодек работает более грубо, но быстрее. Подходит для старых CPU (например, i5 3rd gen), когда важнее скорость, чем идеальная эффективность.\n\n'
            'Баланс → preset=fast\n'
            'Компромисс между скоростью и качеством. Часто это разумный баланс для повседневного использования.\n\n'
            'Качество → preset=slow\n'
            'Кодек делает больше вычислений, тщательнее ищет оптимальное сжатие; кодирование идёт заметно медленнее, но чуть лучше экономит битрейт при том же качестве или даёт чуть лучше качество при том же битрейте.\n\n'
            'Подсказка: если важна скорость на старом ПК, выбирайте 1-pass и профиль Быстро. Если важнее точность размера для CD/DVD, используйте 2-pass.'
        )
        notes_text.configure(state='disabled')

        right = ttk.Frame(middle)
        right.grid(row=0, column=1, sticky='nsew', padx=(5, 0))
        right.rowconfigure(1, weight=1)
        right.columnconfigure(0, weight=1)

        logbox = ttk.LabelFrame(right, text='Лог FFmpeg / диагностика')
        logbox.grid(row=1, column=0, sticky='nsew')
        logbox.rowconfigure(0, weight=1)
        logbox.columnconfigure(0, weight=1)

        self.log_text = tk.Text(logbox, wrap='word', height=12)
        log_scroll = ttk.Scrollbar(logbox, orient='vertical', command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scroll.set)
        self.log_text.grid(row=0, column=0, sticky='nsew', padx=(10, 0), pady=10)
        log_scroll.grid(row=0, column=1, sticky='ns', padx=(0, 10), pady=10)

        self.log_text.insert('1.0', 'Здесь будет вывод FFmpeg.\n')
        self.log_text.configure(state='disabled')

    def get_threads(self):
        try:
            return max(1, min(16, int(self.threads_var.get())))
        except Exception:
            return get_recommended_threads()

    def get_preset(self):
        mode = self.speed_mode_var.get()
        if mode == 'fast':
            return 'faster'
        if mode == 'quality':
            return 'slow'
        return 'fast'

    def copy_logs(self):
        text = self.log_text.get('1.0', 'end').strip()
        self.clipboard_clear()
        self.clipboard_append(text)
        self.update()
        messagebox.showinfo(APP_TITLE, 'Лог скопирован в буфер обмена.')

    def append_log(self, text):
        self.log_text.configure(state='normal')
        self.log_text.insert('end', text + '\n')
        self.log_text.see('end')
        self.log_text.configure(state='disabled')

    def choose_input(self):
        paths = filedialog.askopenfilenames(
            title='Выберите видео (можно несколько)',
            filetypes=[('Видео', '*.mp4 *.mov *.m4v *.avi *.mkv *.3gp *.mts *.m2ts *.webm'), ('Все файлы', '*.*')]
        )
        if not paths:
            return
        for path in paths:
            if path not in self.input_files:
                self.input_files.append(path)
        self._refresh_files_list()

    def remove_selected_inputs(self):
        for idx in sorted(self.files_list.curselection(), reverse=True):
            del self.input_files[idx]
        self._refresh_files_list()

    def clear_inputs(self):
        self.input_files = []
        self._refresh_files_list()

    def _refresh_files_list(self):
        self.files_list.delete(0, 'end')
        for path in self.input_files:
            self.files_list.insert('end', Path(path).name)

        total_mb = 0.0
        for path in self.input_files:
            p = Path(path)
            if p.exists():
                total_mb += p.stat().st_size / (1024 * 1024)

        count = len(self.input_files)
        if count == 0:
            self.source_size_var.set('Файлов не выбрано')
            self.output_name_var.set('')
        elif count == 1:
            self.source_size_var.set(f'Размер исходного файла: {total_mb:.1f} MB')
            self.output_name_var.set(f'{Path(self.input_files[0]).stem}_compressed')
        else:
            self.source_size_var.set(f'Выбрано файлов: {count} | Суммарный размер: {total_mb:.1f} MB')
            self.output_name_var.set('')

    def choose_output_dir(self):
        path = filedialog.askdirectory(title='Выберите папку сохранения')
        if path:
            self.output_dir_var.set(path)

    def get_target_mb(self):
        value = self.target_size_var.get()
        if value == 'CD 700 MB':
            return CD_MB
        if value == 'DVD 4.38 GB':
            return DVD_MB
        return max(1, int(float(self.custom_size_var.get())))

    def output_suffix(self):
        fmt = self.format_var.get()
        if fmt == 'dvd':
            return '.mpg'
        if fmt == 'avi':
            return '.avi'
        return '.mp4'

    def build_output_path_for(self, input_file):
        out_dir = self.output_dir_var.get().strip()
        suffix = self.output_suffix()
        stem = Path(input_file).stem
        if len(self.input_files) == 1:
            out_name = self.output_name_var.get().strip() or f'{stem}_compressed'
        else:
            out_name = f'{stem}_compressed'
        return str(Path(out_dir) / f'{out_name}{suffix}')

    def validate(self):
        if not self.ffmpeg or not self.ffprobe:
            raise ValueError('Не найден ffmpeg/ffprobe. Положите ffmpeg.exe и ffprobe.exe рядом с приложением, в папку codecs/ или ffmpeg/.')
        if not self.input_files:
            raise ValueError('Выберите хотя бы один входной файл')
        for f in self.input_files:
            if not Path(f).exists():
                raise ValueError(f'Входной файл не найден: {f}')
        out_dir = self.output_dir_var.get().strip()
        if not out_dir:
            raise ValueError('Выберите папку сохранения')
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        self.get_target_mb()
        for f in self.input_files:
            self.build_output_path_for(f)

    def start_conversion(self):
        if self.worker and self.worker.is_alive():
            messagebox.showwarning(APP_TITLE, 'Конвертация уже выполняется.')
            return
        try:
            self.validate()
        except Exception as e:
            messagebox.showerror(APP_TITLE, str(e))
            return

        self.progress_var.set(0)
        self.status_var.set('Подготовка...')
        self.details_var.set('')
        self.eta_var.set('ETA: --:--')
        self.stop_requested = False
        self.log_text.configure(state='normal')
        self.log_text.delete('1.0', 'end')
        self.log_text.configure(state='disabled')
        self.worker = threading.Thread(target=self._convert_worker, daemon=True)
        self.worker.start()

    def stop_conversion(self):
        self.stop_requested = True
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.send_signal(signal.SIGINT)
            except Exception:
                try:
                    self.proc.terminate()
                except Exception:
                    pass
        self.status_var.set('Остановка...')

    def _notify_error(self, text):
        self.msg_queue.put(('error', text[-5000:]))

    def _run_ffmpeg_progress(self, cmd, pass_index=1, total_passes=1):
        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            universal_newlines=True
        )
        last_lines = []

        for raw in self.proc.stdout:
            line = raw.strip()
            if line:
                last_lines.append(line)
                if len(last_lines) > 150:
                    last_lines = last_lines[-150:]
                self.msg_queue.put(('log', line))

            if self.stop_requested:
                break

            if line.startswith('out_time_ms='):
                val = line.split('=', 1)[1]
                sec = safe_float(val) / 1000000.0
                local_progress = min(1.0, sec / self.duration) if self.duration > 0 else 0
                within_file = ((pass_index - 1) + local_progress) / total_passes
                total = max(1, self.total_files)
                overall_fraction = (self.current_file_index + within_file) / total
                overall = overall_fraction * 100
                elapsed = max(0.1, time.time() - self.start_time)
                eta = int(elapsed / overall_fraction - elapsed) if overall_fraction > 0 else 0
                self.msg_queue.put(('progress', overall))
                self.msg_queue.put(('status',
                    f'Файл {self.current_file_index + 1}/{total}, проход {pass_index}/{total_passes}: {overall:.1f}%'))
                self.msg_queue.put(('eta', f'ETA: {format_seconds(eta)}'))
                self.msg_queue.put(('details', f'Обработано: {format_seconds(sec)} / {format_seconds(self.duration)}'))

        code = self.proc.wait()
        self.proc = None
        return code, '\n'.join(last_lines)

    def _cleanup_pass_logs(self, pass_base):
        for ext in ['-0.log', '-0.log.mbtree', '.log', '.log.mbtree']:
            try:
                f = Path(pass_base + ext)
                if f.exists():
                    f.unlink()
            except Exception:
                pass

    def _build_video_common(self, video_kbps, preset, threads, fmt):
        # Downscale to at most MAX_MP4_WIDTH, but never upscale a smaller source.
        scale = f'scale=min({MAX_MP4_WIDTH}\\,iw):-2,setsar=1'
        if fmt == 'avi':
            return [
                '-vf', scale,
                '-c:v', 'mpeg4',
                '-vtag', 'XVID',
                '-pix_fmt', 'yuv420p',
                '-threads', str(threads),
                '-b:v', f'{video_kbps}k'
            ]
        return [
            '-vf', scale,
            '-c:v', 'libx264',
            '-preset', preset,
            '-pix_fmt', 'yuv420p',
            '-threads', str(threads),
            '-b:v', f'{video_kbps}k'
        ]

    def _convert_single(self, input_file, output_file, target_mb, preset, threads, fmt, duration):
        self.duration = duration
        if self.duration <= 0:
            raise RuntimeError(f'Не удалось определить длительность видео: {Path(input_file).name}')

        if fmt == 'dvd':
            audio_kbps = 224
            video_kbps, _, _ = compute_bitrates(target_mb, self.duration)
            self.msg_queue.put(('details', f'Цель: {target_mb} MB, video bitrate: {video_kbps} kbps, audio bitrate: {audio_kbps} kbps'))
            cmd = [
                self.ffmpeg, '-y', '-i', input_file,
                '-vf', 'scale=720:-2:force_original_aspect_ratio=decrease,setsar=1',
                '-c:v', 'mpeg2video', '-pix_fmt', 'yuv420p', '-threads', str(threads),
                '-b:v', f'{video_kbps}k', '-maxrate:v', f'{min(video_kbps + 1200, 9000)}k', '-bufsize:v', '1835k',
                '-c:a', 'mp2', '-b:a', f'{audio_kbps}k', '-ar', '48000',
                '-progress', 'pipe:1', '-nostats', output_file
            ]
            code, logtxt = self._run_ffmpeg_progress(cmd, 1, 1)
            if code != 0:
                raise RuntimeError(logtxt or 'FFmpeg завершился с ошибкой.')
            return

        audio_codec = 'libmp3lame' if fmt == 'avi' else 'aac'
        pass_format = 'avi' if fmt == 'avi' else 'mp4'
        extra_mux = [] if fmt == 'avi' else ['-movflags', '+faststart']
        video_kbps, audio_kbps, _ = compute_bitrates(target_mb, self.duration)
        common = self._build_video_common(video_kbps, preset, threads, fmt)
        self.msg_queue.put(('details', f'Цель: {target_mb} MB, video bitrate: {video_kbps} kbps, audio bitrate: {audio_kbps} kbps'))

        if self.compress_mode_var.get() == '1pass':
            cmd = [
                self.ffmpeg, '-y', '-i', input_file,
                *common,
                '-c:a', audio_codec, '-b:a', f'{audio_kbps}k', '-ac', '2',
                *extra_mux,
                '-progress', 'pipe:1', '-nostats', output_file
            ]
            code, logtxt = self._run_ffmpeg_progress(cmd, 1, 1)
            if code != 0:
                raise RuntimeError(logtxt or 'Ошибка 1-pass FFmpeg.')
            return

        out_path = Path(output_file)
        pass_base = str(out_path.parent / f'{out_path.stem}_ffmpeg2pass')
        null_out = 'NUL' if os.name == 'nt' else '/dev/null'

        pass1 = [
            self.ffmpeg, '-y', '-i', input_file,
            '-map', '0:v:0',
            *common,
            '-pass', '1', '-passlogfile', pass_base,
            '-an', '-f', pass_format,
            '-progress', 'pipe:1', '-nostats', null_out
        ]
        pass2 = [
            self.ffmpeg, '-y', '-i', input_file,
            *common,
            '-pass', '2', '-passlogfile', pass_base,
            '-c:a', audio_codec, '-b:a', f'{audio_kbps}k', '-ac', '2',
            *extra_mux,
            '-progress', 'pipe:1', '-nostats', output_file
        ]

        code1, log1 = self._run_ffmpeg_progress(pass1, 1, 2)
        if code1 != 0:
            raise RuntimeError(log1 or 'Ошибка первого прохода FFmpeg.')

        code2, log2 = self._run_ffmpeg_progress(pass2, 2, 2)
        if code2 != 0:
            raise RuntimeError(log2 or 'Ошибка второго прохода FFmpeg.')

        final_size = Path(output_file).stat().st_size / (1024 * 1024) if Path(output_file).exists() else 0
        overshoot = final_size - target_mb

        if overshoot > TARGET_OVERSHOOT_MB:
            self.msg_queue.put(('log', f'Автокоррекция: файл вышел больше цели на {overshoot:.2f} MB'))
            correction_ratio = target_mb / final_size if final_size > 0 else 1.0
            corrected_video_kbps = max(MIN_VIDEO_KBPS, int(video_kbps * correction_ratio * 0.995))
            corrected_output = str(out_path.with_name(out_path.stem + '_tmp_corrected' + out_path.suffix))

            self._cleanup_pass_logs(pass_base)
            common2 = self._build_video_common(corrected_video_kbps, preset, threads, fmt)

            pass1c = [
                self.ffmpeg, '-y', '-i', input_file,
                '-map', '0:v:0',
                *common2,
                '-pass', '1', '-passlogfile', pass_base,
                '-an', '-f', pass_format,
                '-progress', 'pipe:1', '-nostats', null_out
            ]
            pass2c = [
                self.ffmpeg, '-y', '-i', input_file,
                *common2,
                '-pass', '2', '-passlogfile', pass_base,
                '-c:a', audio_codec, '-b:a', f'{audio_kbps}k', '-ac', '2',
                *extra_mux,
                '-progress', 'pipe:1', '-nostats', corrected_output
            ]

            code1c, log1c = self._run_ffmpeg_progress(pass1c, 1, 2)
            if code1c != 0:
                raise RuntimeError(log1c or 'Ошибка корректирующего прохода 1.')

            code2c, log2c = self._run_ffmpeg_progress(pass2c, 2, 2)
            if code2c != 0:
                raise RuntimeError(log2c or 'Ошибка корректирующего прохода 2.')

            corrected_size = Path(corrected_output).stat().st_size / (1024 * 1024) if Path(corrected_output).exists() else 0
            if corrected_size <= final_size and Path(corrected_output).exists():
                try:
                    Path(output_file).unlink(missing_ok=True)
                except Exception:
                    pass
                Path(corrected_output).replace(output_file)
            else:
                try:
                    Path(corrected_output).unlink(missing_ok=True)
                except Exception:
                    pass

        self._cleanup_pass_logs(pass_base)

    def _convert_worker(self):
        try:
            files = list(self.input_files)
            self.total_files = len(files)
            target_mb = self.get_target_mb()
            fmt = self.format_var.get()
            preset = self.get_preset()
            threads = self.get_threads()
            self.msg_queue.put(('log',
                f'Файлов: {self.total_files}, формат={fmt}, preset={preset}, threads={threads}, mode={self.compress_mode_var.get()}'))

            durations = []
            for f in files:
                info = probe_media(self.ffprobe, f)
                d = info['duration']
                if d <= 0:
                    raise RuntimeError(f'Не удалось определить длительность видео: {Path(f).name}')
                durations.append(d)
            total_duration = sum(durations)

            multi = self.total_files > 1
            if multi:
                self.msg_queue.put(('log',
                    f'Общий бюджет: {target_mb} MB на {self.total_files} файлов, '
                    f'распределяется пропорционально длительности.'))

            self.start_time = time.time()
            results = []

            for idx, input_file in enumerate(files):
                if self.stop_requested:
                    break
                self.current_file_index = idx
                if multi and total_duration > 0:
                    file_target_mb = target_mb * durations[idx] / total_duration
                else:
                    file_target_mb = target_mb
                output_file = self.build_output_path_for(input_file)
                self.msg_queue.put(('log',
                    f'--- Файл {idx + 1}/{self.total_files}: {Path(input_file).name} '
                    f'(доля цели: {file_target_mb:.1f} MB) ---'))
                self._convert_single(input_file, output_file, file_target_mb, preset, threads, fmt, durations[idx])

                if self.stop_requested:
                    break

                final_size = Path(output_file).stat().st_size / (1024 * 1024) if Path(output_file).exists() else 0
                results.append((output_file, final_size))
                self.msg_queue.put(('log',
                    f'Готов: {Path(output_file).name} | Размер: {final_size:.1f} MB '
                    f'(доля цели: {file_target_mb:.1f} MB)'))

            if self.stop_requested:
                self.msg_queue.put(('status', 'Операция остановлена пользователем.'))
                return

            self.msg_queue.put(('progress', 100))
            total_final = sum(sz for _, sz in results)

            if len(results) > 1:
                total_diff = total_final - target_mb
                summary = ' | '.join(f'{Path(p).name}: {sz:.1f} MB' for p, sz in results)
                self.msg_queue.put(('status', f'Готово. Обработано файлов: {len(results)}.'))
                self.msg_queue.put(('details',
                    f'Суммарный размер: {total_final:.1f} MB / цель {target_mb} MB | '
                    f'Суммарное отклонение: {total_diff:+.1f} MB. {summary}'))
            elif results:
                p, sz = results[0]
                self.msg_queue.put(('status', 'Готово.'))
                self.msg_queue.put(('details',
                    f'Файл сохранен: {p} | Размер: {sz:.1f} MB | Отклонение: {sz - target_mb:+.1f} MB'))

            self.msg_queue.put(('done', (results, target_mb)))

        except Exception as e:
            self._notify_error(str(e))
        finally:
            self.proc = None

    def _poll_queue(self):
        try:
            while True:
                kind, value = self.msg_queue.get_nowait()
                if kind == 'progress':
                    self.progress_var.set(value)
                elif kind == 'status':
                    self.status_var.set(value)
                elif kind == 'eta':
                    self.eta_var.set(value)
                elif kind == 'details':
                    self.details_var.set(value)
                elif kind == 'log':
                    self.append_log(value)
                elif kind == 'error':
                    self.status_var.set('Ошибка')
                    self.append_log('ERROR: ' + value)
                    messagebox.showerror(APP_TITLE, value)
                elif kind == 'done':
                    results, target_mb = value
                    if len(results) > 1:
                        total_final = sum(sz for _, sz in results)
                        total_diff = total_final - target_mb
                        lines = '\n'.join(f'{Path(p).name} — {sz:.1f} MB' for p, sz in results)
                        messagebox.showinfo(
                            APP_TITLE,
                            f'Конвертация завершена. Файлов: {len(results)}\n{lines}\n\n'
                            f'Суммарный размер: {total_final:.1f} MB / цель {target_mb} MB\n'
                            f'Суммарное отклонение: {total_diff:+.1f} MB'
                        )
                    elif results:
                        p, sz = results[0]
                        messagebox.showinfo(APP_TITLE, f'Конвертация завершена.\n{p}\nРазмер: {sz:.1f} MB')
        except queue.Empty:
            pass
        self.after(250, self._poll_queue)

    def _update_system_usage(self):
        self.cpu_var.set(f'CPU: {psutil.cpu_percent(interval=None):.0f}%')
        self.ram_var.set(f'RAM: {psutil.virtual_memory().percent:.0f}%')
        self.after(1000, self._update_system_usage)

    def on_close(self):
        if self.proc and self.proc.poll() is None:
            if not messagebox.askyesno(APP_TITLE, 'Идет конвертация. Закрыть приложение?'):
                return
            self.stop_conversion()
        self.destroy()


if __name__ == '__main__':
    app = App()
    app.mainloop()