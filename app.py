"""Отдельный сервис сайта AMURA на Render (не трогает amura-price-hook).
Запуск на Render: gunicorn app:app --workers 1 --threads 8 --timeout 60
(один воркер — коды SMS и вход через Telegram хранятся в памяти процесса)."""
import bg
import os
import traceback

from flask import Flask, jsonify, redirect, request
from werkzeug.exceptions import HTTPException

from admin import bp as admin_bp
from order_hook import alert, bp

app = Flask(__name__)
READONLY = os.environ.get("AMURA_READONLY") == "1"   # ночь переезда: Render только читает, записи ждут новый сервер


@app.before_request
def _readonly():
    """AMURA_READONLY=1 (ставится на Render на время финальной копии базы): любые записи — 503 с «повторите позже».
    Telegram, Meta и платёжные системы повторяют вебхук сами — после смены DNS повтор придёт на новый сервер.
    Отчёты сервера (/ops/) и проверка сертификатов (/.well-known/acme-challenge/) работают."""
    host = request.host.split(":")[0].lower()
    if READONLY and host.endswith(".onrender.com") and request.method != "OPTIONS" and not request.path.startswith(("/ops/", "/.well-known/")):
        # старый адрес (приложение «AMURA — панель управления», установленное с amura-shop-api.onrender.com) —
        # на новый сервер с тем же путём и параметрами; 308 сохраняет метод и тело (Хиро, 05.11.2026)
        from flask import redirect
        qs = request.query_string.decode("latin-1")
        to = "https://admin.amura.kz" + request.path + ("?" + qs if qs else "")
        return redirect(to, 301 if request.method in ("GET", "HEAD") else 308)
    if READONLY and request.method not in ("GET", "HEAD", "OPTIONS") and not request.path.startswith(("/ops/", "/.well-known/")):
        if FORWARD_TO:                                   # после смены DNS: записи (вебхуки, заказы) — на новый сервер
            try:
                return _forward()
            except Exception as e:
                print("Пересылка на сервер не удалась:", request.path[:60], e.__class__.__name__, str(e)[:120], flush=True)
        r = jsonify(ok=False, error="Система AMURA переезжает на новый сервер — повторите через 15 минут")
        r.status_code, r.headers["Retry-After"] = 503, "600"
        return r


FORWARD_TO = os.environ.get("AMURA_FORWARD_TO", "")     # IP нового сервера (Hoster.kz); пусто — только 503


def _forward():
    """Запрос как есть — на новый сервер по https (соединение по IP, проверка сертификата нашего домена).
    Для тех, у кого ещё старый DNS (Telegram, Meta, покупатели): вебхук и заказ не теряются и не ждут кэша."""
    import certifi
    import urllib3
    from flask import Response
    host = request.host.split(":")[0].lower()
    if not (host == "amura.kz" or host.endswith(".amura.kz")):
        host = "api.amura.kz"                            # amura-shop-api.onrender.com и т. п. — то же приложение на сервере
    pool = urllib3.HTTPSConnectionPool(FORWARD_TO, 443, server_hostname=host, assert_hostname=host, cert_reqs="CERT_REQUIRED",
                                       ca_certs=certifi.where(), timeout=urllib3.Timeout(connect=5, read=60), retries=False)
    skip = {"host", "content-length", "connection", "accept-encoding", "transfer-encoding"}
    headers = {k: v for k, v in request.headers.items() if k.lower() not in skip}
    headers.update({"Host": host, "X-Amura-Forwarded": "render"})
    r = pool.request(request.method, request.full_path.rstrip("?"), body=request.get_data(), headers=headers, redirect=False)
    print(f"Переслано на сервер: {request.method} {request.path[:60]} → {r.status}", flush=True)
    out = Response(r.data, status=r.status)
    for k, v in r.headers.items():
        if k.lower() in ("content-type", "location", "retry-after"):
            out.headers[k] = v
    return out


from opt_site import bp as opt_site_bp  # noqa: E402
app.register_blueprint(opt_site_bp)   # opt.amura.kz — оптовый сайт (первым: на этом адресе только сайт)
app.register_blueprint(bp)
app.register_blueprint(admin_bp)
from wa import bp as wa_bp  # noqa: E402
app.register_blueprint(wa_bp)
from ig import bp as ig_bp  # noqa: E402
app.register_blueprint(ig_bp)
from webchat import bp as webchat_bp  # noqa: E402
app.register_blueprint(webchat_bp)
from groups import bp as groups_bp  # noqa: E402
app.register_blueprint(groups_bp)
from checkout import bp as checkout_bp  # noqa: E402
app.register_blueprint(checkout_bp)
from reviews import bp as reviews_bp  # noqa: E402
app.register_blueprint(reviews_bp)
from freedom import bp as freedom_bp  # noqa: E402
app.register_blueprint(freedom_bp)
import freedom  # noqa: E402
freedom.start()                   # оплаты картой, не записанные в МойСклад, — повтор в фоне
from apipay import bp as apipay_bp  # noqa: E402
app.register_blueprint(apipay_bp)
import apipay  # noqa: E402
apipay.start()
from care import bp as care_bp  # noqa: E402
app.register_blueprint(care_bp)
import care  # noqa: E402
care.start()                      # уход: тексты «Состав простым языком» по каталогу — заранее, в фоне                    # оплата Kaspi (ApiPay): сверка неоплаченных счетов раз в минуту
from marketplaces import bp as marketplaces_bp  # noqa: E402
app.register_blueprint(marketplaces_bp)
from agent import bp as agent_bp  # noqa: E402
from site_price import bp as site_price_bp  # noqa: E402
app.register_blueprint(site_price_bp)  # цена розничного сайта — «оптовый магазин для всех» (выключатель владельца)
from ms_goods import bp as ms_goods_bp  # noqa: E402
app.register_blueprint(ms_goods_bp)   # /pub/msimg/<код>/<n>.jpg — фото товаров МС для WB/Ozon (публично, только фото)
app.register_blueprint(agent_bp)      # рабочее место менеджера WB/Ozon: /agent/api/* по MP_AGENT_TOKEN, заявки — на согласование владельцу
from mpkeys import bp as mpkeys_bp  # noqa: E402
app.register_blueprint(mpkeys_bp)     # «Настройки → Ключи площадок»: ключи из базы (зашифрованы) важнее app.env
import mpkeys  # noqa: E402
mpkeys.start()                    # до площадок: ключи из базы — в окружение процесса
import marketplaces  # noqa: E402
marketplaces.start()              # каналы продаж: заказы Ozon/WB → МойСклад, остатки → маркетплейсы
from suppliers import bp as suppliers_bp  # noqa: E402
app.register_blueprint(suppliers_bp)  # поставщики на опте (модуль «Поставщики», выключен по умолчанию)
import suppliers  # noqa: E402
suppliers.start()                 # остатки и цены поставщиков раз в 15 минут (только при включённом модуле)
import sup_orders  # noqa: E402
sup_orders.start()
import planfact  # noqa: E402
planfact.start()                  # план / факт на главной: пересчёт в фоне раз в 3 минуты, главная показывает готовое
import unreserve  # noqa: E402
unreserve.start()                 # автоснятие резерва: заказы без оплаты и отгрузки старше N часов (модуль в «Настройках»)                # заказы у соседей: напоминание владельцу, если сосед не ответил 30 минут
from sources import bp as sources_bp  # noqa: E402
app.register_blueprint(sources_bp)
from wishes import bp as wishes_bp  # noqa: E402
app.register_blueprint(wishes_bp)
from catalog_status import bp as catalog_status_bp  # noqa: E402
app.register_blueprint(catalog_status_bp)
from partners import bp as partners_bp  # noqa: E402
app.register_blueprint(partners_bp)
from hits import bp as hits_bp  # noqa: E402
app.register_blueprint(hits_bp)
from analytics import bp as analytics_bp  # noqa: E402
app.register_blueprint(analytics_bp)
from retail_stats import bp as retail_stats_bp  # noqa: E402
app.register_blueprint(retail_stats_bp)
from badge import bp as badge_bp  # noqa: E402
app.register_blueprint(badge_bp)           # синяя галочка «оригинал» на сайте — правила владельца (25.11.2026)
from kpi import bp as kpi_bp  # noqa: E402
app.register_blueprint(kpi_bp)             # KPI сотрудников: план, факт, бонус (модуль, 26.11.2026)
import kpi as _kpi  # noqa: E402
_kpi.start_poller()                        # KPI: текущий месяц пересчитывается в фоне раз в 10 минут
from retail_econ import bp as retail_econ_bp  # noqa: E402
app.register_blueprint(retail_econ_bp)     # экономика розничных заказов (владелец 20.11.2026)
from courier import bp as courier_bp  # noqa: E402
app.register_blueprint(courier_bp)
from cdek_orders import bp as cdek_bp  # noqa: E402
app.register_blueprint(cdek_bp)            # отправления СДЭК из системы AMURA (20.11.2026)
from ops import bp as ops_bp  # noqa: E402
app.register_blueprint(ops_bp)          # сервер на Hoster.kz: ключи и подписанные отчёты (переезд, вариант В)
import courier  # noqa: E402
courier.start_poller()
import cdek_orders  # noqa: E402
cdek_orders.start_poller()              # статусы отправлений СДЭК — раз в 30 минут            # статусы курьера Яндекса — в фоне, для «Моих заказов» на сайте


SLOW_SEC = 3.0                     # запросы системы AMURA дольше этого — в лог «SLOW <путь> <мс>» (ищем, что тормозит)


@app.before_request
def _t0():
    from flask import g
    import time
    g.t0 = time.time()


@app.after_request
def _nosniff(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")     # браузер не угадывает тип файла (аудит 07.12.2026)
    return resp


@app.after_request
def _slow(resp):
    from flask import g
    import time
    t0 = g.get("t0")
    if t0 and request.path.startswith("/admin/api/"):
        ms = (time.time() - t0) * 1000
        if ms >= SLOW_SEC * 1000:
            print(f"SLOW {request.method} {request.path} {ms:.0f} мс ({resp.status_code})", flush=True)
    return resp


@app.get("/")
def health():
    if request.host.lower().startswith("admin."):   # admin.amura.kz открывает панель сразу
        return redirect("/admin", 302)
    return jsonify(ok=True, service="amura-shop-api")


@app.errorhandler(Exception)
def on_error(e):
    if isinstance(e, HTTPException):
        return e
    tb = traceback.format_exc()
    print(tb, flush=True)
    alert("err:" + request.path, f"ошибка на сервере\n{request.method} {request.path}\n{e.__class__.__name__}: {str(e)[:300]}\n\n{tb[-700:]}")
    return jsonify(ok=False, error="Что-то пошло не так, попробуйте ещё раз через минуту"), 500


def _watchdog():
    """Самопроверка вместо Health Check в настройках Render: раз в 30 с сервер запрашивает сам себя.
    3 неудачи подряд (всё зависло) — оповещение владельцу и выход процесса; gunicorn сразу поднимает новый."""
    import os
    import threading
    import time
    import urllib.request

    port = os.environ.get("PORT")
    if not port:
        return

    def loop():
        time.sleep(60)
        fails = 0
        while True:
            try:
                ok = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=20).status == 200
            except Exception:
                ok = False
            fails = 0 if ok else fails + 1
            if fails >= 3:
                alert("watchdog", "сервер перестал отвечать — перезапускаю", every=0)
                os._exit(1)
            time.sleep(30)

    bg.start(loop)


_watchdog()


def rss_mb():
    """Сколько памяти занимает процесс сейчас (МБ), 0 — если не узнать (не Linux)."""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


CGROUP = "/sys/fs/cgroup"                          # память всего контейнера (её и считает Render, по ней и SIGKILL)


def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def cgroup_mem():
    """Память контейнера, МБ: {"total", "work" (без неактивного файлового кэша — его ядро отдаёт само), "anon", "file",
    "shmem" (tmpfs), "kernel", "sock"}; {} — не Linux. cgroup v2 (memory.current) или v1 (memory/memory.usage_in_bytes)."""
    v2 = _read(f"{CGROUP}/memory.current").strip()
    if v2:
        total, raw = int(v2), _read(f"{CGROUP}/memory.stat")
    else:
        v1 = _read(f"{CGROUP}/memory/memory.usage_in_bytes").strip()
        if not v1:
            return {}
        total, raw = int(v1), _read(f"{CGROUP}/memory/memory.stat")
    st = {}
    for line in raw.splitlines():
        k, _, v = line.partition(" ")
        if v.strip().isdigit():
            st[k] = int(v)
    g = lambda *ks: next((st[k] for k in ks if k in st), 0)
    mb = lambda b: b // (1 << 20)
    inactive = g("total_inactive_file", "inactive_file")      # v1: свой inactive_file — только корень, total_ — со всеми
    return {"total": mb(total), "work": mb(max(0, total - inactive)), "anon": mb(g("anon", "total_rss")),
            "file": mb(g("file", "total_cache")), "shmem": mb(g("total_shmem", "shmem")),
            "kernel": mb(g("kernel", "kernel_stack") + g("slab")), "sock": mb(g("sock"))}


def top_procs(n=4):
    """Самые большие процессы контейнера: [(имя, pid, МБ)] — видно, растёт ли воркер, мастер gunicorn или кто-то ещё."""
    out = []
    for pid in os.listdir("/proc") if os.path.isdir("/proc") else []:
        if not pid.isdigit():
            continue
        name, rss = "", 0
        for line in _read(f"/proc/{pid}/status").splitlines():
            if line.startswith("Name:"):
                name = line.split(None, 1)[1].strip() if len(line.split()) > 1 else ""
            elif line.startswith("VmRSS:"):
                rss = int(line.split()[1]) // 1024
        if rss:
            out.append((name, int(pid), rss))
    return sorted(out, key=lambda x: -x[2])[:n]


def thread_groups(n=6):
    """Потоки процесса по именам без номеров: «ThreadPoolExecutor» — рабочие потоки gunicorn (до GUNICORN_THREADS),
    «Thread (_loop)» — фоновые циклы, «Thread (run)» и т. п. — разовые. → [(имя, сколько)], самые частые первыми."""
    import re
    import threading
    cnt = {}
    for t in threading.enumerate():
        k = re.sub(r"[-_]\d+", "", t.name)
        cnt[k] = cnt.get(k, 0) + 1
    return sorted(cnt.items(), key=lambda x: -x[1])[:n]


def top_objects(n=5):
    """Самые многочисленные объекты Python (по типам) — видно, если в памяти копятся данные."""
    import gc
    cnt = {}
    for o in gc.get_objects():
        k = type(o).__name__
        cnt[k] = cnt.get(k, 0) + 1
    return sorted(cnt.items(), key=lambda x: -x[1])[:n]


def mem_step(limit, trim=None, log=print):
    """Один шаг memguard: вернуть системе свободную память и решить, что перезапускать.
    None — всё в порядке; "worker" — воркер сам больше limit МБ; "all" — контейнер (без файлового кэша) больше limit,
    а воркер нет: растёт что-то другое — перезапускаем весь gunicorn (Render поднимет сервис заново), а не ждём SIGKILL."""
    if trim:
        try:
            trim(0)
        except Exception:
            pass
    rss, cg = rss_mb(), cgroup_mem()
    log(f"MEM rss={rss} МБ, потоков {__import__('threading').active_count()}"
        + (f"; контейнер {cg['total']} МБ (рабочая {cg['work']}: anon {cg['anon']}, файлы {cg['file']}, tmpfs {cg['shmem']}, "
           f"ядро {cg['kernel']}, сокеты {cg['sock']})" if cg else "")
        + "; процессы " + ", ".join(f"{nm}[{pid}] {mb}" for nm, pid, mb in top_procs())
        + "; потоки " + ", ".join(f"{k} {v}" for k, v in thread_groups())
        + "; объекты " + ", ".join(f"{k} {v}" for k, v in top_objects()), flush=True)
    if rss > limit:
        return "worker"
    if cg and cg["work"] > limit:
        return "all"
    return None


def _memguard():
    """Раз в 5 минут свободная память возвращается системе (malloc_trim). Порог MEM_LIMIT_MB (по умолчанию 430 из 512 МБ
    на Render): воркер больше — плавный перезапуск воркера (SIGTERM себе: запросы дорабатывают, gunicorn поднимает новый);
    контейнер больше (рост не в воркере) — SIGTERM мастеру gunicorn, Render поднимает сервис заново. Оба лучше SIGKILL
    посреди запроса. Раз в час — строка «MEM …» с разбивкой памяти контейнера и самыми большими процессами."""
    import ctypes
    import signal
    import threading
    import time

    if not os.environ.get("PORT"):
        return
    limit = int(os.environ.get("MEM_LIMIT_MB", "430"))
    try:
        trim = ctypes.CDLL("libc.so.6").malloc_trim
    except (OSError, AttributeError):
        trim = None

    def loop():
        n = 0
        while True:
            time.sleep(300)
            n += 1
            what = mem_step(limit, trim, log=print if n % 12 == 1 else (lambda *a, **k: None))
            if what:
                mem_step(limit, None)                      # снимок в лог перед перезапуском
                print(f"MEM выше {limit} МБ — плавный перезапуск " + ("воркера" if what == "worker" else "сервиса"), flush=True)
                alert("mem", f"память сервера выше {limit} МБ — плавный перезапуск " + ("воркера" if what == "worker" else "сервиса"),
                      every=3600)
                os.kill(os.getpid() if what == "worker" else os.getppid(), signal.SIGTERM)
                return

    bg.start(loop)


_memguard()

if __import__("os").environ.get("PORT"):          # только на сервере: разделы-дубли МойСклад один раз выключаются (17.10.2026)
    import modules  # noqa: E402
    modules.simplify_1017()
    import threading  # noqa: E402
    import admin as _admin  # noqa: E402
    bg.start(_admin.warm)   # первые нажатия после обновления не ждут МойСклад
    if not READONLY:
        import hooks  # noqa: E402
        bg.start(hooks.check)   # куда смотрят вебхуки; Telegram с onrender.com → PUBLIC_URL (переезд, 04.11.2026)


if __name__ == "__main__":
    import os
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
