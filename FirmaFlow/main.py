import os
import re
import sys
import time
import shutil
import json
import urllib.request
import urllib.error
import threading
import queue
from dataclasses import dataclass
from typing import Optional, List
from urllib.parse import urljoin

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from PIL import Image, ImageOps, ImageTk
import numpy as np

# --- BLOCO DE IMPORTAÇÕES SEGURAS ---
try:
    import cv2
except ImportError:
    cv2 = None

try:
    import easyocr
except ImportError:
    easyocr = None

try:
    import pytesseract
except ImportError:
    pytesseract = None

# Configuração para Playwright funcionar em .EXE (PyInstaller)
try:
    user_local_appdata = os.getenv('LOCALAPPDATA')
    if user_local_appdata:
        browsers_path = os.path.join(user_local_appdata, 'ms-playwright')
        if os.path.isdir(browsers_path):
             os.environ['PLAYWRIGHT_BROWSERS_PATH'] = browsers_path
except Exception:
    pass

try:
    from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
except ImportError:
    sync_playwright = None
    PlaywrightTimeoutError = type('PlaywrightTimeoutError', (Exception,), {})

# --- CONSTANTES GLOBAIS ---
APP_TITLE = "FirmaFlow - Automação Inteligente de Fichas"
APP_BRAND = "FirmaFlow"
APP_SUBTITLE = "Automação Inteligente de Fichas de Firma"
AUTH_TIMEOUT_SECONDS = 15
DEFAULT_URL = "https://cartorioanisiodeabreu.foxinline.com/Notario-war/uploadFichas.xhtml"
DEFAULT_TESSERACT = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
DEFAULT_WAIT_MS = 2500
DEFAULT_LOGIN_WAIT_SECONDS = 20

CPF_RE = re.compile(r"\b\d{3}\.\d{3}\.\d{3}-\d{2}\b")

# --- ESTRUTURAS DE DADOS ---
@dataclass
class DocumentJob:
    original_path: str
    filename: str

@dataclass
class AppConfig:
    base_folder: str
    url: str
    tesseract_cmd: str
    headless: bool = False
    wait_ms: int = DEFAULT_WAIT_MS
    login_wait_seconds: int = DEFAULT_LOGIN_WAIT_SECONDS

# --- CLASSE DE LOG ---
class Logger:
    def __init__(self, q: queue.Queue):
        self.q = q
    def log(self, level: str, msg: str): self.q.put((level, msg))
    def info(self, msg: str): self.log("info", msg)
    def ok(self, msg: str): self.log("ok", msg)
    def warn(self, msg: str): self.log("warn", msg)
    def error(self, msg: str): self.log("error", msg)

# --- CLASSE DE OCR ---
class OCRHelper:
    def __init__(self, tesseract_cmd: str, logger: Logger):
        self.logger = logger
        self.tesseract_cmd = tesseract_cmd
        self.tesseract_available = pytesseract is not None
        self.easyocr_available = easyocr is not None
        self.reader = None

        if self.easyocr_available:
            try:
                self.logger.info("Inicializando modelo de IA (EasyOCR)...")
                self.reader = easyocr.Reader(['pt'], gpu=False)
                self.logger.ok("IA pronta para leitura.")
            except Exception as e:
                self.logger.error(f"Erro EasyOCR: {e}")
                self.easyocr_available = False

        if self.tesseract_available: self._configure_tesseract()

    def _configure_tesseract(self):
        if self.tesseract_cmd and os.path.isfile(self.tesseract_cmd):
            pytesseract.pytesseract.tesseract_cmd = self.tesseract_cmd
        else:
            self.tesseract_available = False

    def preprocess_image(self, img_path: str) -> Image.Image:
        with Image.open(img_path) as orig_img:
            img = orig_img.convert("RGB")
        img = ImageOps.exif_transpose(img)
        img = ImageOps.grayscale(img)
        # Melhora resolução para a IA não "se perder"
        if img.width < 1500:
            scale = 1500 / img.width
            img = img.resize((int(img.width * scale), int(img.height * scale)), Image.Resampling.LANCZOS)
        return img

    def image_to_text(self, img_path: str) -> str:
        if not self.easyocr_available and not self.tesseract_available: return ""
        try:
            image = self.preprocess_image(img_path)
            image_np = np.array(image)
        except Exception: return ""

        full_text = ""
        if self.easyocr_available and self.reader:
            try:
                # detail=0 retorna apenas o texto na ordem de leitura (cima para baixo)
                results = self.reader.readtext(image_np, detail=0, paragraph=True)
                if results: full_text = "\n".join(results)
            except Exception: pass

        if not full_text and self.tesseract_available:
            try:
                text = pytesseract.image_to_string(image, lang="por").strip()
                if text: full_text = text
            except Exception: pass

        return full_text.strip()

    # ====== CÉREBRO DA IA 5.0 (FOCO NO TOPO DA PÁGINA) ======
    def extract_ficha_code(self, text: str) -> Optional[str]:
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        flat_text = " ".join(lines).lower()
        candidates = {}

        # Palavras de contexto
        kw_positive = ["ficha", "cartão", "cartao", "assinatura", "firma"]
        kw_prefix = [r"nº", r"n°", r"n\.o", r"no\.", r"\bno\b", r"\bn\b", "numero", "número", "num"]
        
        # Filtros de exclusão (Para não ler endereço como ficha)
        neg_patterns = [
            r"livro.*?", r"folha.*?", r"fls.*?", r"cep.*?", r"rg.*?", r"cpf.*?", r"selo.*?",
            r"endereço.*?", r"rua.*?", r"avenida.*?", r"bairro.*?", r"povoado.*?", r"praça.*?"
        ]

        # Extrai todos os números na ordem de leitura (cima para baixo)
        all_nums_in_order = re.findall(r"\b\d{1,7}\b", flat_text)
        
        # Remove duplicatas mantendo a ordem
        seen = set()
        unique_nums_ordered = [n for n in all_nums_in_order if not (n in seen or seen.add(n))]

        for idx, num in enumerate(unique_nums_ordered):
            # Filtros básicos (Ignora anos e CPFs parciais)
            if len(num) == 4 and 1900 <= int(num) <= 2050: continue
            if len(num) > 8: continue

            score = 0.0
            is_dead = False

            # --- REGRA 1: Posição no Topo (A sua dica de ouro!) ---
            if idx == 0: score += 250.0 # Primeiro número lido no papel
            elif idx == 1: score += 120.0 # Segundo número lido
            elif idx == 2: score += 60.0 # Terceiro número lido

            # --- REGRA 2: Filtro Raio-X Anti-Endereço ---
            for neg in neg_patterns:
                # Se a palavra proibida estiver a até 40 caracteres antes do número
                if re.search(neg + r".{0,40}?\b" + num + r"\b", flat_text):
                    score -= 600.0
                    is_dead = True
                    break

            if is_dead:
                candidates[num] = score
                continue

            # --- REGRA 3: Contexto da Linha ---
            for line in lines:
                low_line = line.lower()
                if num not in low_line: continue
                if low_line.strip() == num: score += 90.0
                if any(p in low_line for p in kw_positive): score += 50.0
                for pref in kw_prefix:
                    if re.search(rf"{pref}\s*[:\-]?\s*{num}\b", low_line):
                        score += 150.0
                        break

            candidates[num] = max(candidates.get(num, 0.0), score)

        if not candidates: return None
        valid = {k: v for k, v in candidates.items() if v > 0}
        if not valid: return None

        ordered = sorted(valid.items(), key=lambda kv: kv[1], reverse=True)
        self.logger.info(f"Inteligência Top-Page (Ranking): {ordered}")
        return ordered[0][0]

# --- CLASSE DE AUTOMAÇÃO WEB ---
class SiteBot:
    def __init__(self, config: AppConfig, logger: Logger):
        self.config = config
        self.logger = logger
        self.playwright = None
        self.browser = None
        self.page = None

    def start(self):
        if not sync_playwright: raise ImportError("Playwright não instalado.")
        try:
            self.playwright = sync_playwright().start()
            self.browser = self.playwright.chromium.launch(headless=self.config.headless)
            self.page = self.browser.new_page()
            self.logger.info("Abrindo site do cartório...")
            self.page.goto(self.config.url, timeout=60000)
            self.logger.ok("Site carregado.")
        except Exception as e:
            self.logger.error(f"Erro Navegador: {e}")
            self.stop()
            raise

    def stop(self):
        try:
            if self.browser: self.browser.close()
            if self.playwright: self.playwright.stop()
        except Exception: pass

    def attach_file(self, file_path: str):
        try:
            self.logger.info("Fazendo upload direto...")
            # Seleciona o primeiro input de arquivo que encontrar (Botão Anexar)
            self.page.locator('input[type="file"]').first.set_input_files([file_path])
            time.sleep(2) # Pausa para garantir o início do upload
        except Exception as e:
            self.logger.error(f"Erro Upload: {e}")
            raise

    def confirm_upload(self):
        try:
            # Tenta clicar em Salvar ou Iniciar Upload se os botões aparecerem
            for btn in ['button:has-text("Salvar")', 'button.ui-fileupload-upload']:
                loc = self.page.locator(btn)
                if loc.is_visible():
                    loc.click()
                    self.page.wait_for_load_state("networkidle", timeout=10000)
                    break
        except Exception: pass

# --- CLASSE DE PROCESSAMENTO ---
class Processor:
    def __init__(self, config: AppConfig, logger: Logger):
        self.config = config
        self.logger = logger
        self.ocr = OCRHelper(config.tesseract_cmd, logger)
        self.bot = SiteBot(config, logger)
        self.stop_requested = threading.Event()

    def run(self):
        processed_dir = os.path.join(self.config.base_folder, "processados")
        failed_dir = os.path.join(self.config.base_folder, "falhas")
        os.makedirs(processed_dir, exist_ok=True)
        os.makedirs(failed_dir, exist_ok=True)

        try:
            self.bot.start()
            self.logger.info(f"Aguarde {self.config.login_wait_seconds}s para o login...")
            for s in range(self.config.login_wait_seconds, 0, -1):
                if self.stop_requested.is_set(): return
                time.sleep(1)

            # Busca imagens na pasta
            files = [f for f in os.listdir(self.config.base_folder) if f.lower().endswith(('.jpg', '.jpeg', '.png'))]
            if not files:
                self.logger.warn("Nenhuma imagem encontrada na pasta.")
                return

            for i, filename in enumerate(files):
                if self.stop_requested.is_set(): break
                orig_path = os.path.join(self.config.base_folder, filename)
                self.logger.info(f"[{i+1}/{len(files)}] Lendo: {filename}")

                try:
                    # Limpa a página para o próximo
                    self.bot.page.goto(self.config.url, wait_until="domcontentloaded")
                    
                    text = self.ocr.image_to_text(orig_path)
                    ficha = self.ocr.extract_ficha_code(text)
                    
                    if not ficha: raise ValueError("Número da ficha não identificado.")
                    
                    self.logger.ok(f"Identificado como Ficha: {ficha}")
                    
                    # Renomeia para upload
                    ext = os.path.splitext(filename)[1]
                    temp_path = os.path.join(self.config.base_folder, f"{ficha}{ext}")
                    
                    if os.path.exists(temp_path) and temp_path != orig_path: os.remove(temp_path)
                    shutil.move(orig_path, temp_path)

                    self.bot.attach_file(temp_path)
                    self.bot.confirm_upload()

                    # Sistema de Espera Teimosa para mover (Evita WinError 32)
                    final_path = os.path.join(processed_dir, f"{ficha}{ext}")
                    for _ in range(15):
                        try:
                            if os.path.exists(final_path): os.remove(final_path)
                            shutil.move(temp_path, final_path)
                            self.logger.ok(f"Concluído com sucesso.")
                            break
                        except PermissionError: time.sleep(1)

                except Exception as e:
                    self.logger.error(f"Erro no arquivo {filename}: {e}")
                    try:
                        shutil.move(orig_path, os.path.join(failed_dir, filename))
                    except Exception: pass

        finally:
            self.bot.stop()
            self.logger.info("Processamento finalizado.")


# --- CONFIGURAÇÃO DE AUTENTICAÇÃO / LICENÇA ---
def _app_dir() -> str:
    """Retorna a pasta do EXE ou do script."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))

def load_runtime_config() -> dict:
    """
    Lê firmaflow_config.json ao lado do executável.
    A URL também pode ser definida pela variável FIRMAFLOW_API_URL.
    """
    cfg = {
        "api_url": os.getenv("FIRMAFLOW_API_URL", "").strip(),
        "allow_offline": False,
    }
    cfg_path = os.path.join(_app_dir(), "firmaflow_config.json")
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                file_cfg = json.load(f)
            if isinstance(file_cfg, dict):
                cfg.update(file_cfg)
        except Exception:
            pass
    return cfg

@dataclass
class AuthSession:
    username: str
    display_name: str
    token: str
    expires_at: int

class AuthClient:
    def __init__(self, api_url: str):
        self.api_url = (api_url or "").strip().rstrip("/")

    def _request(self, method: str, path: str, payload: Optional[dict] = None,
                 token: Optional[str] = None) -> dict:
        if not self.api_url or "SEU-SERVICO" in self.api_url:
            raise RuntimeError(
                "A URL do servidor de login ainda não foi configurada. "
                "Edite o arquivo firmaflow_config.json."
            )

        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"

        req = urllib.request.Request(
            self.api_url + path,
            data=data,
            headers=headers,
            method=method,
        )

        try:
            with urllib.request.urlopen(req, timeout=AUTH_TIMEOUT_SECONDS) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as e:
            try:
                body = e.read().decode("utf-8", errors="replace")
                detail = json.loads(body).get("detail", body)
            except Exception:
                detail = f"HTTP {e.code}"
            raise RuntimeError(str(detail))
        except urllib.error.URLError as e:
            raise RuntimeError(
                "Não foi possível conectar ao servidor de autenticação. "
                "Verifique sua internet e tente novamente."
            ) from e

    def login(self, username: str, password: str) -> AuthSession:
        result = self._request(
            "POST",
            "/api/login",
            {"username": username.strip(), "password": password},
        )
        return AuthSession(
            username=result["username"],
            display_name=result.get("display_name") or result["username"],
            token=result["token"],
            expires_at=int(result.get("expires_at", 0)),
        )

    def health(self) -> dict:
        return self._request("GET", "/health")

    def register(self, display_name: str, username: str, password: str) -> dict:
        return self._request(
            "POST",
            "/api/register",
            {
                "display_name": display_name.strip(),
                "username": username.strip(),
                "password": password,
            },
        )

    def validate(self, token: str) -> dict:
        return self._request("GET", "/api/session", token=token)


class LoginWindow(tk.Tk):
    def __init__(self):
        super().__init__()
        self.session: Optional[AuthSession] = None
        self.runtime_cfg = load_runtime_config()
        self.auth = AuthClient(self.runtime_cfg.get("api_url", ""))

        # O Login/Cadastro abre imediatamente. A API é despertada em segundo plano.
        self.server_ready = False
        self.server_checking = False
        self.server_attempt = 0
        self.pending_action = None
        self.server_check_interval_ms = 4000

        self.title(f"{APP_BRAND} - Acesso")
        self.geometry("570x720")
        self.minsize(500, 560)
        self.configure(bg="#f5f7fb")

        self._configure_styles()
        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self.destroy)

        # A primeira consulta a /health também serve para despertar o Render Free.
        self.after(250, self._start_server_check)

    def _configure_styles(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        style.configure("Login.TFrame", background="#ffffff")
        style.configure(
            "Title.TLabel",
            background="#ffffff",
            foreground="#111827",
            font=("Segoe UI Semibold", 22),
        )
        style.configure(
            "Subtitle.TLabel",
            background="#ffffff",
            foreground="#6b7280",
            font=("Segoe UI", 10),
        )
        style.configure(
            "Field.TLabel",
            background="#ffffff",
            foreground="#374151",
            font=("Segoe UI Semibold", 10),
        )
        style.configure(
            "Info.TLabel",
            background="#ffffff",
            foreground="#6b7280",
            font=("Segoe UI", 9),
        )
        style.configure(
            "Login.TButton",
            font=("Segoe UI Semibold", 11),
            padding=(12, 11),
        )
        style.configure(
            "Register.TButton",
            font=("Segoe UI Semibold", 11),
            padding=(12, 11),
        )
        style.configure("TNotebook", background="#ffffff", borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            font=("Segoe UI Semibold", 10),
            padding=(18, 10),
        )

    def _load_logo(self, parent):
        logo_path = os.path.join(_app_dir(), "assets", "logo.png")
        if not os.path.isfile(logo_path):
            return None
        try:
            img = Image.open(logo_path).convert("RGBA")
            img.thumbnail((118, 118), Image.Resampling.LANCZOS)
            photo = ImageTk.PhotoImage(img)
            lbl = tk.Label(parent, image=photo, bg="#ffffff")
            lbl.image = photo
            lbl.pack(pady=(4, 10))
            return lbl
        except Exception:
            return None

    def _build_ui(self):
        # Canvas + scrollbar tornam toda a tela navegável verticalmente.
        shell = tk.Frame(self, bg="#f5f7fb")
        shell.pack(fill="both", expand=True)

        self.canvas = tk.Canvas(
            shell,
            bg="#f5f7fb",
            highlightthickness=0,
            borderwidth=0,
        )
        self.v_scroll = ttk.Scrollbar(
            shell,
            orient="vertical",
            command=self.canvas.yview,
        )
        self.canvas.configure(yscrollcommand=self.v_scroll.set)

        self.v_scroll.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.scroll_content = tk.Frame(self.canvas, bg="#f5f7fb")
        self.canvas_window = self.canvas.create_window(
            (0, 0),
            window=self.scroll_content,
            anchor="nw",
        )

        self.scroll_content.bind("<Configure>", self._update_scrollregion)
        self.canvas.bind("<Configure>", self._resize_canvas_window)
        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel)
        self.canvas.bind_all("<Button-4>", self._on_mousewheel_linux)
        self.canvas.bind_all("<Button-5>", self._on_mousewheel_linux)

        container = tk.Frame(self.scroll_content, bg="#f5f7fb")
        container.pack(fill="x", padx=34, pady=30)

        card = ttk.Frame(container, style="Login.TFrame", padding=30)
        card.pack(fill="x")

        self._load_logo(card)

        ttk.Label(card, text=APP_BRAND, style="Title.TLabel").pack()
        ttk.Label(
            card,
            text=APP_SUBTITLE,
            style="Subtitle.TLabel",
        ).pack(pady=(4, 16))

        # Status do servidor: a tela continua utilizável enquanto o Render inicia.
        self.server_status_var = tk.StringVar(value="Servidor: verificando conexão...")
        self.server_status_label = tk.Label(
            card,
            textvariable=self.server_status_var,
            bg="#fff7ed",
            fg="#b45309",
            font=("Segoe UI Semibold", 9),
            padx=10,
            pady=8,
            wraplength=410,
            justify="center",
        )
        self.server_status_label.pack(fill="x", pady=(0, 14))

        self.notebook = ttk.Notebook(card)
        self.notebook.pack(fill="both", expand=True)

        login_tab = ttk.Frame(self.notebook, style="Login.TFrame", padding=(8, 22, 8, 8))
        register_tab = ttk.Frame(self.notebook, style="Login.TFrame", padding=(8, 22, 8, 8))
        self.notebook.add(login_tab, text="  Entrar  ")
        self.notebook.add(register_tab, text="  Cadastrar  ")

        self._build_login_tab(login_tab)
        self._build_register_tab(register_tab)

        tk.Label(
            card,
            text="Acesso protegido por autenticação online",
            bg="#ffffff",
            fg="#9ca3af",
            font=("Segoe UI", 8),
        ).pack(pady=(22, 0))

        self.bind("<Return>", self._handle_enter)

    def _build_login_tab(self, parent):
        ttk.Label(parent, text="Usuário", style="Field.TLabel").pack(anchor="w")
        self.user_var = tk.StringVar()
        self.user_entry = ttk.Entry(
            parent,
            textvariable=self.user_var,
            font=("Segoe UI", 11),
        )
        self.user_entry.pack(fill="x", ipady=8, pady=(6, 16))
        self.user_entry.focus_set()

        ttk.Label(parent, text="Senha", style="Field.TLabel").pack(anchor="w")
        self.pass_var = tk.StringVar()
        self.pass_entry = ttk.Entry(
            parent,
            textvariable=self.pass_var,
            show="•",
            font=("Segoe UI", 11),
        )
        self.pass_entry.pack(fill="x", ipady=8, pady=(6, 8))

        self.show_password = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            parent,
            text="Mostrar senha",
            variable=self.show_password,
            command=self._toggle_password,
        ).pack(anchor="w", pady=(0, 18))

        self.status_var = tk.StringVar(value="")
        self.status_label = tk.Label(
            parent,
            textvariable=self.status_var,
            bg="#ffffff",
            fg="#b91c1c",
            font=("Segoe UI", 9),
            wraplength=410,
            justify="left",
        )
        self.status_label.pack(fill="x", pady=(0, 12))

        self.btn_login = ttk.Button(
            parent,
            text="ENTRAR NO SISTEMA",
            style="Login.TButton",
            command=self._do_login,
        )
        self.btn_login.pack(fill="x")

    def _build_register_tab(self, parent):
        ttk.Label(
            parent,
            text="Crie sua conta e acesse o FirmaFlow imediatamente após o cadastro.",
            style="Info.TLabel",
            wraplength=410,
            justify="left",
        ).pack(fill="x", pady=(0, 18))

        ttk.Label(parent, text="Nome completo", style="Field.TLabel").pack(anchor="w")
        self.reg_name_var = tk.StringVar()
        self.reg_name_entry = ttk.Entry(
            parent,
            textvariable=self.reg_name_var,
            font=("Segoe UI", 11),
        )
        self.reg_name_entry.pack(fill="x", ipady=8, pady=(6, 14))

        ttk.Label(parent, text="Usuário", style="Field.TLabel").pack(anchor="w")
        self.reg_user_var = tk.StringVar()
        self.reg_user_entry = ttk.Entry(
            parent,
            textvariable=self.reg_user_var,
            font=("Segoe UI", 11),
        )
        self.reg_user_entry.pack(fill="x", ipady=8, pady=(6, 14))

        ttk.Label(parent, text="Senha", style="Field.TLabel").pack(anchor="w")
        self.reg_pass_var = tk.StringVar()
        self.reg_pass_entry = ttk.Entry(
            parent,
            textvariable=self.reg_pass_var,
            show="•",
            font=("Segoe UI", 11),
        )
        self.reg_pass_entry.pack(fill="x", ipady=8, pady=(6, 14))

        ttk.Label(parent, text="Confirmar senha", style="Field.TLabel").pack(anchor="w")
        self.reg_confirm_var = tk.StringVar()
        self.reg_confirm_entry = ttk.Entry(
            parent,
            textvariable=self.reg_confirm_var,
            show="•",
            font=("Segoe UI", 11),
        )
        self.reg_confirm_entry.pack(fill="x", ipady=8, pady=(6, 8))

        self.show_reg_password = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            parent,
            text="Mostrar senhas",
            variable=self.show_reg_password,
            command=self._toggle_register_password,
        ).pack(anchor="w", pady=(0, 18))

        self.register_status_var = tk.StringVar(value="")
        self.register_status_label = tk.Label(
            parent,
            textvariable=self.register_status_var,
            bg="#ffffff",
            fg="#b91c1c",
            font=("Segoe UI", 9),
            wraplength=410,
            justify="left",
        )
        self.register_status_label.pack(fill="x", pady=(0, 12))

        self.btn_register = ttk.Button(
            parent,
            text="CRIAR MINHA CONTA",
            style="Register.TButton",
            command=self._do_register,
        )
        self.btn_register.pack(fill="x")

    def _update_scrollregion(self, _event=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _resize_canvas_window(self, event):
        # Ocupa toda a largura útil, descontando uma pequena margem.
        self.canvas.itemconfigure(
            self.canvas_window,
            width=max(event.width, 1),
        )

    def _on_mousewheel(self, event):
        if event.delta:
            self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _on_mousewheel_linux(self, event):
        if event.num == 4:
            self.canvas.yview_scroll(-1, "units")
        elif event.num == 5:
            self.canvas.yview_scroll(1, "units")

    def _start_server_check(self):
        """Consulta /health sem bloquear a interface de login."""
        if self.server_ready or self.server_checking:
            return

        self.server_checking = True
        self.server_attempt += 1
        self._set_server_status(
            f"Servidor: iniciando/verificando... tentativa {self.server_attempt}",
            state="warming",
        )
        threading.Thread(target=self._server_check_worker, daemon=True).start()

    def _server_check_worker(self):
        try:
            result = self.auth.health()
            if not bool(result.get("ok")):
                raise RuntimeError("Servidor respondeu sem status saudável.")
            self.after(0, self._server_online)
        except Exception:
            self.after(0, self._server_still_warming)

    def _server_online(self):
        self.server_checking = False
        self.server_ready = True
        self._set_server_status("Servidor: online e pronto para uso.", state="online")

        pending = self.pending_action
        self.pending_action = None

        # Se o usuário já clicou em Entrar/Cadastrar, executa automaticamente.
        if pending:
            action, args = pending
            if action == "login":
                self._begin_login_request(*args)
            elif action == "register":
                self._begin_register_request(*args)

    def _server_still_warming(self):
        self.server_checking = False
        if self.server_ready:
            return

        self._set_server_status(
            "Servidor: despertando o Render. Você pode preencher os dados normalmente.",
            state="warming",
        )
        self.after(self.server_check_interval_ms, self._start_server_check)

    def _set_server_status(self, text: str, state: str = "warming"):
        self.server_status_var.set(text)
        if state == "online":
            self.server_status_label.configure(bg="#ecfdf3", fg="#08783e")
        elif state == "offline":
            self.server_status_label.configure(bg="#fef2f2", fg="#b91c1c")
        else:
            self.server_status_label.configure(bg="#fff7ed", fg="#b45309")

    def _handle_enter(self, _event=None):
        focused = self.focus_get()
        register_widgets = {
            self.reg_name_entry,
            self.reg_user_entry,
            self.reg_pass_entry,
            self.reg_confirm_entry,
        }
        if focused in register_widgets:
            self._do_register()
        else:
            self._do_login()

    def _toggle_password(self):
        self.pass_entry.configure(show="" if self.show_password.get() else "•")

    def _toggle_register_password(self):
        show = "" if self.show_reg_password.get() else "•"
        self.reg_pass_entry.configure(show=show)
        self.reg_confirm_entry.configure(show=show)

    def _do_login(self):
        username = self.user_var.get().strip()
        password = self.pass_var.get()

        if not username or not password:
            self.status_label.configure(fg="#b91c1c")
            self.status_var.set("Informe usuário e senha.")
            return

        if not self.server_ready:
            self.pending_action = ("login", (username, password))
            self.btn_login.configure(state="disabled")
            self.status_label.configure(fg="#b45309")
            self.status_var.set(
                "Dados recebidos. O servidor está iniciando; o login será feito automaticamente."
            )
            self._start_server_check()
            return

        self._begin_login_request(username, password)

    def _begin_login_request(self, username: str, password: str):
        self.btn_login.configure(state="disabled")
        self.status_label.configure(fg="#374151")
        self.status_var.set("Validando acesso...")
        threading.Thread(
            target=self._login_worker,
            args=(username, password),
            daemon=True,
        ).start()

    def _login_worker(self, username: str, password: str):
        try:
            session = self.auth.login(username, password)
            self.after(0, lambda: self._login_success(session))
        except Exception as e:
            self.after(0, lambda: self._login_failed(str(e)))

    def _login_success(self, session: AuthSession):
        self.session = session
        self.destroy()

    def _login_failed(self, message: str):
        self.status_label.configure(fg="#b91c1c")
        self.status_var.set(message)
        self.btn_login.configure(state="normal")

        low = message.lower()
        if (
            "não foi possível conectar" in low
            or "timeout" in low
            or "timed out" in low
            or "servidor" in low and "conectar" in low
        ):
            self.server_ready = False
            self._set_server_status(
                "Servidor: conexão interrompida. Tentando restabelecer...",
                state="warming",
            )
            self._start_server_check()
        else:
            self.pass_var.set("")
            self.pass_entry.focus_set()

    def _do_register(self):
        display_name = self.reg_name_var.get().strip()
        username = self.reg_user_var.get().strip()
        password = self.reg_pass_var.get()
        confirm = self.reg_confirm_var.get()

        if len(display_name) < 3:
            self._register_failed("Informe seu nome completo.")
            return
        if len(username) < 3:
            self._register_failed("O usuário deve ter pelo menos 3 caracteres.")
            return
        if len(password) < 6:
            self._register_failed("A senha deve ter pelo menos 6 caracteres.")
            return
        if password != confirm:
            self._register_failed("As senhas não conferem.")
            return

        if not self.server_ready:
            self.pending_action = (
                "register",
                (display_name, username, password),
            )
            self.btn_register.configure(state="disabled")
            self.register_status_label.configure(fg="#b45309")
            self.register_status_var.set(
                "Cadastro preparado. O servidor está iniciando e será enviado automaticamente."
            )
            self._start_server_check()
            return

        self._begin_register_request(display_name, username, password)

    def _begin_register_request(self, display_name: str, username: str, password: str):
        self.btn_register.configure(state="disabled")
        self.register_status_label.configure(fg="#374151")
        self.register_status_var.set("Enviando cadastro...")
        threading.Thread(
            target=self._register_worker,
            args=(display_name, username, password),
            daemon=True,
        ).start()

    def _register_worker(self, display_name: str, username: str, password: str):
        try:
            result = self.auth.register(display_name, username, password)
            self.after(0, lambda: self._register_success(result))
        except Exception as e:
            self.after(0, lambda: self._register_failed(str(e)))

    def _register_success(self, _result: dict):
        username = self.reg_user_var.get().strip()
        self.register_status_label.configure(fg="#08783e")
        self.register_status_var.set("Cadastro criado com sucesso. Sua conta já está ativa.")
        self.btn_register.configure(state="normal")
        self.user_var.set(username)
        self.status_label.configure(fg="#08783e")
        self.status_var.set("Conta criada. Informe sua senha para entrar.")
        self.reg_pass_var.set("")
        self.reg_confirm_var.set("")
        try:
            self.notebook.select(0)
        except Exception:
            pass
        self.pass_entry.focus_set()

    def _register_failed(self, message: str):
        self.register_status_label.configure(fg="#b91c1c")
        self.register_status_var.set(message)
        self.btn_register.configure(state="normal")

        low = message.lower()
        if (
            "não foi possível conectar" in low
            or "timeout" in low
            or "timed out" in low
        ):
            self.server_ready = False
            self._set_server_status(
                "Servidor: conexão interrompida. Tentando restabelecer...",
                state="warming",
            )
            self._start_server_check()


# --- INTERFACE GRÁFICA ---
class App(tk.Tk):
    def __init__(self, session: AuthSession, auth_client: AuthClient):
        super().__init__()
        self.session = session
        self.auth_client = auth_client
        self.title(APP_TITLE)
        self.geometry("900x650")
        self.log_queue = queue.Queue()
        self.logger = Logger(self.log_queue)
        self._create_widgets()
        self.after(100, self._process_logs)

    def _create_widgets(self):
        main = ttk.Frame(self, padding=10)
        main.pack(fill=tk.BOTH, expand=True)

        user_bar = ttk.Frame(main)
        user_bar.pack(fill=tk.X, pady=(0, 12))
        ttk.Label(user_bar, text=f"{APP_BRAND}  •  Usuário: {self.session.display_name}").pack(side=tk.LEFT)
        ttk.Label(user_bar, text="Acesso autenticado", foreground="green").pack(side=tk.RIGHT)

        # Pasta
        ttk.Label(main, text="Pasta com as Imagens:").pack(anchor=tk.W)
        self.folder_var = tk.StringVar(value=os.path.join(os.getcwd(), "clientes"))
        f_frame = ttk.Frame(main)
        f_frame.pack(fill=tk.X, pady=(0, 10))
        ttk.Entry(f_frame, textvariable=self.folder_var).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(f_frame, text="Abrir", command=self._select_dir).pack(side=tk.LEFT)

        # Login Time
        ttk.Label(main, text="Segundos para Login:").pack(anchor=tk.W)
        self.login_var = tk.IntVar(value=20)
        ttk.Spinbox(main, from_=5, to=300, textvariable=self.login_var).pack(anchor=tk.W, pady=(0,10))

        # Log
        self.log_text = tk.Text(main, state=tk.DISABLED, height=15)
        self.log_text.pack(fill=tk.BOTH, expand=True)
        self.log_text.tag_configure("info", foreground="black")
        self.log_text.tag_configure("ok", foreground="green")
        self.log_text.tag_configure("error", foreground="red")

        # Botões
        self.btn_start = ttk.Button(main, text="INICIAR PROCESSAMENTO", command=self._start)
        self.btn_start.pack(pady=10, ipady=5, fill=tk.X)

    def _select_dir(self):
        d = filedialog.askdirectory()
        if d: self.folder_var.set(d)

    def _process_logs(self):
        while not self.log_queue.empty():
            lvl, msg = self.log_queue.get()
            if lvl == "__end__":
                self.btn_start.config(state=tk.NORMAL)
            else:
                self.log_text.config(state=tk.NORMAL)
                self.log_text.insert(tk.END, f"[{lvl.upper()}] {msg}\n", lvl)
                self.log_text.config(state=tk.DISABLED)
                self.log_text.see(tk.END)
        self.after(100, self._process_logs)

    def _start(self):
        try:
            self.auth_client.validate(self.session.token)
        except Exception as e:
            messagebox.showerror('Sessão inválida', f'Seu acesso precisa ser autenticado novamente.\n\n{e}')
            self.destroy()
            return

        self.btn_start.config(state=tk.DISABLED)
        config = AppConfig(
            base_folder=self.folder_var.get(),
            url=DEFAULT_URL,
            tesseract_cmd=DEFAULT_TESSERACT,
            login_wait_seconds=self.login_var.get()
        )
        self.processor = Processor(config, self.logger)
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        self.processor.run()
        self.log_queue.put(("__end__", ""))

if __name__ == "__main__":
    login = LoginWindow()
    login.mainloop()

    if login.session:
        App(login.session, login.auth).mainloop()
