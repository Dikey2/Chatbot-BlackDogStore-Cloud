"""Pruebas de carga y estrés con Locust. Solo contra Docker Compose local.

Perfiles (se eligen por nombre de clase en la línea de comandos):

- ``Lectura``: cliente de demostración que solo consulta (health, FAQ,
  historial propio, perfil). No escribe en PostgreSQL.
- ``LecturaAsesor``: asesor de demostración que recorre la bandeja paginada.
  No escribe en PostgreSQL.
- ``Escritura``: usuario nuevo y ficticio que se registra, inicia sesión y
  conversa con el chatbot. Escribe usuarios, tokens, conversaciones y mensajes.
- ``Widget``: visitante anónimo del widget público (sin cuenta): carga la
  configuración, abre una sesión, conversa y consulta su historial como lo hace
  ``widget.js``. Envía la cabecera ``Origin`` de un dominio autorizado.

Modalidades:

- A (solicitudes totales): ``TOTAL_REQUESTS=1000`` detiene la prueba al
  enviar ese número de peticiones, sin importar cuántos usuarios haya.
- B (usuarios concurrentes): ``TOTAL_REQUESTS=0`` (sin límite) junto con
  ``--users`` y ``--run-time``.

Las cuentas de lectura son las de ``seed_demo``; su contraseña llega por la
variable ``DEMO_PASSWORD`` y nunca se escribe en este archivo ni en los
resultados.

Guardado automático (pensado para la interfaz web en vivo, servicio
``locust-ui`` de ``docker-compose.loadtest.yml``): si ``RESULTS_NAME`` tiene
valor, cada vez que una prueba se detiene (botón Stop, fin del presupuesto
``TOTAL_REQUESTS`` o cierre de Locust) se escriben en ``resultados/``:

- ``<fecha>_<RESULTS_NAME>_stats.csv``: resumen por ruta y total.
- ``<fecha>_<RESULTS_NAME>_failures.csv`` y ``_exceptions.csv``.
- ``<fecha>_<RESULTS_NAME>.html``: el reporte de Locust con sus gráficos.

Sin ``RESULTS_NAME`` no se guarda nada aquí: ``ejecutar.sh`` ya guarda con
``--csv`` y ``--html``.
"""
import csv
import os
import random
import uuid
from datetime import datetime
from pathlib import Path

import gevent
from locust import HttpUser, between, events, task
from locust.exception import StopUser
from locust.html import get_html_report
from locust.stats import PERCENTILES_TO_REPORT, StatsCSV

PASSWORD = "Clave-ficticia-123"
QUESTIONS = [
    "¿Cuál es el horario de atención?",
    "¿Tienen garantía?",
    "¿Qué servicios técnicos ofrecen?",
    "¿Cuánto cuesta la laptop X?",
]
DEMO_PASSWORD = os.environ.get("DEMO_PASSWORD", "")
TOTAL = int(os.environ.get("TOTAL_REQUESTS", "0"))
remaining = TOTAL


RESULTS_NAME = os.environ.get("RESULTS_NAME", "").strip()
RESULTS_DIR = Path(__file__).resolve().parent / "resultados"
_saved = False


@events.test_start.add_listener
def _reset_budget(**_):
    global remaining, _saved
    remaining = TOTAL
    _saved = False


def _save_results(environment):
    """Escribe los resultados de la prueba que acaba de terminar (una vez por prueba)."""
    global _saved
    if not RESULTS_NAME or _saved or not environment.stats.total.num_requests:
        return
    _saved = True
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = RESULTS_DIR / f"{stamp}_{RESULTS_NAME}"
    RESULTS_DIR.mkdir(exist_ok=True)
    writer = StatsCSV(environment, PERCENTILES_TO_REPORT)
    for suffix, write in (
        ("_stats.csv", writer.requests_csv),
        ("_failures.csv", writer.failures_csv),
        ("_exceptions.csv", writer.exceptions_csv),
    ):
        with open(f"{base}{suffix}", "w", newline="", encoding="utf-8") as f:
            write(csv.writer(f))
    with open(f"{base}.html", "w", encoding="utf-8") as f:
        f.write(get_html_report(environment, show_download_link=False))
    print(f"Resultados guardados en loadtest/resultados/{base.name}_*")


@events.test_stop.add_listener
def _save_on_stop(environment, **_):
    _save_results(environment)


@events.quitting.add_listener
def _save_on_quit(environment, **_):
    # Ctrl+C durante una prueba: test_stop puede no llegar a dispararse.
    _save_results(environment)


class Base(HttpUser):
    abstract = True
    wait_time = between(0.1, 0.5)

    def take(self):
        """Modalidad A: reserva una petición del total; al agotarse termina la prueba."""
        global remaining
        if TOTAL <= 0:
            return
        if remaining <= 0:
            runner = self.environment.runner
            if self.environment.web_ui is None:
                runner.quit()
            elif remaining == 0:
                # Interfaz web: se detiene la prueba sin cerrar Locust, así la página
                # sigue mostrando los resultados. Se lanza aparte porque stop() mata
                # a los usuarios, incluido el que está ejecutando esta línea.
                remaining -= 1
                gevent.spawn(runner.stop)
            raise StopUser()
        remaining -= 1

    def login(self, email, password):
        self.take()
        response = self.client.post(
            "/api/auth/login/", json={"email": email, "password": password}
        )
        if response.status_code != 200:
            # El fallo ya queda contado por Locust; sin sesión el usuario no sigue.
            raise StopUser()
        self.auth = {"Authorization": f"Token {response.json()['token']}"}

    def get(self, path, name=None, auth=True):
        self.take()
        return self.client.get(path, headers=self.auth if auth else None, name=name)


class Lectura(Base):
    """Solo lectura con el cliente de demostración."""

    def on_start(self):
        if not DEMO_PASSWORD:
            raise RuntimeError("Falta DEMO_PASSWORD para las pruebas de lectura.")
        self.login("cliente@example.com", DEMO_PASSWORD)

    @task(1)
    def health(self):
        self.get("/api/health/", auth=False)

    @task(3)
    def faqs(self):
        self.get("/api/faqs/", auth=False)

    @task(2)
    def historial(self):
        self.get("/api/chat/conversations/", name="/api/chat/conversations/ (propias)")

    @task(2)
    def ultima(self):
        self.get("/api/chat/conversations/latest/")

    @task(1)
    def perfil(self):
        self.get("/api/users/me/")


class LecturaAsesor(Base):
    """Solo lectura: bandeja paginada del asesor sobre todas las conversaciones."""

    def on_start(self):
        if not DEMO_PASSWORD:
            raise RuntimeError("Falta DEMO_PASSWORD para las pruebas de lectura.")
        self.login("asesor@example.com", DEMO_PASSWORD)
        # Solo se piden páginas que existen (máximo 5 por estado): una página
        # inexistente responde 404 y mediría un error de la prueba, no del servidor.
        # "abierta" no se usa: con el perfil Widget en paralelo, las abiertas pasan
        # a derivadas y sus páginas desaparecen durante la prueba (404 de la prueba).
        self.pages = {}
        for status in ("derivada", "cerrada"):
            count = self.get(
                f"/api/chat/conversations/?status={status}",
                name="/api/chat/conversations/?status=[estado]&page=[n]",
            ).json().get("count", 0)
            if count:
                self.pages[status] = min(5, -(-count // 20))
        if not self.pages:
            raise StopUser()

    @task
    def bandeja(self):
        status = random.choice(list(self.pages))
        page = random.randint(1, self.pages[status])
        self.get(
            f"/api/chat/conversations/?status={status}&page={page}",
            name="/api/chat/conversations/?status=[estado]&page=[n]",
        )


class Escritura(Base):
    """Escribe en PostgreSQL: registro, login y chat con datos ficticios."""

    def on_start(self):
        email = f"carga-{uuid.uuid4().hex[:12]}@example.com"
        self.take()
        self.client.post(
            "/api/auth/register/",
            json={"name": "Usuario de Carga", "email": email, "password": PASSWORD},
        )
        self.login(email, PASSWORD)
        self.conversation = None
        self.turn = 0

    @task(4)
    def chat(self):
        self.take()
        self.turn += 1
        body = {"message": QUESTIONS[self.turn % len(QUESTIONS)]}
        if self.conversation:
            body["conversation_id"] = self.conversation
        response = self.client.post("/api/chat/messages/", json=body, headers=self.auth)
        if response.status_code == 201:
            self.conversation = response.json()["conversation"]["id"]

    @task(1)
    def historial(self):
        self.get("/api/chat/conversations/latest/")

    @task(1)
    def faqs(self):
        self.get("/api/faqs/", auth=False)

    @task(1)
    def health(self):
        self.get("/api/health/", auth=False)


WIDGET_ID = os.environ.get("WIDGET_ID", "bd_demo_blackdog")
WIDGET_ORIGIN = os.environ.get("WIDGET_ORIGIN", "http://localhost:3002")


class Widget(Base):
    """Visitante anónimo del widget: el flujo real de widget.js."""

    def on_start(self):
        self.base = f"/api/widget/{WIDGET_ID}"
        self.headers = {"Origin": WIDGET_ORIGIN}
        self.take()
        self.client.get(f"{self.base}/config/", headers=self.headers, name="/api/widget/[id]/config/")
        self.take()
        response = self.client.post(
            f"{self.base}/session/", json={}, headers=self.headers, name="/api/widget/[id]/session/"
        )
        if response.status_code != 201:
            raise StopUser()
        self.headers = {**self.headers, "X-Visitor-Token": response.json()["token"]}
        self.turn = 0
        self.last = 0

    @task(3)
    def mensaje(self):
        self.take()
        self.turn += 1
        response = self.client.post(
            f"{self.base}/messages/",
            json={"message": QUESTIONS[self.turn % len(QUESTIONS)]},
            headers=self.headers,
            name="/api/widget/[id]/messages/",
        )
        if response.status_code == 201:
            self.last = response.json()["bot_message"]["id"]

    @task(4)
    def sondeo(self):
        # widget.js consulta respuestas nuevas del asesor cada pocos segundos.
        self.take()
        self.client.get(
            f"{self.base}/conversation/?after={self.last}",
            headers=self.headers,
            name="/api/widget/[id]/conversation/",
        )
