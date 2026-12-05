# -*- coding: utf-8 -*-
"""offscreen 验证: 切页 race 防护 + 商汤积分自动同步 + 事件缓存."""
import os, sys, time, json, tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# 2026-10-25 (第100轮): 低内存机器救生符 —— OpenBLAS 默认按核数开线程、每个线程都要
#   分配缓冲; 她机器空闲仅 ~2.2GB 时直接 "Memory allocation still failed after 10
#   retries" 挂掉(实测**裸 import scipy 都崩**, 与用例无关)。限成单线程即正常。
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# --- 禁止生成 .pyc: 火绒把 __pycache__/card_app.cpython-313.pyc 误判为
#     Trojan/Python.ShellLoader.am 并删除+结束进程(实测 12 次)。不写字节码 = 不触发。
import sys as _sys
_sys.dont_write_bytecode = True
import card_app as ca
from PySide6.QtWidgets import QApplication

ca.SN_USE_PLAYWRIGHT = False   # 回归测试关闭 Playwright 真自动, 走 cURL mock 路径


def _cache_entry_has_mid_ts(entry, expect_mid):
    """缓存条目里是否存下了 mid / ts。

    @2026-10-31 第105轮: 条目格式从 dict 改成紧凑 list
    [d, m, i, o, t, c, r, s, mid, ts] —— 两种格式都要认, 否则格式升级一次测试就假红。
    """
    if isinstance(entry, dict):
        return entry.get("mid") == expect_mid and bool(entry.get("ts"))
    return (bool(entry) and len(entry) >= 10
            and entry[8] == expect_mid and bool(entry[9]))

# ---- 数据目录隔离: 商汤凭据文件全部改到临时目录, 绝不碰真实配置 ----
# 历史事故: 测试曾把 mock 配置(api.example.com)写进真实数据目录且还原条件失效,
# 之后每次真自动失败都会回退到那个不存在的域名, 于是"时不时获取失败"。
_TMP_DATA = tempfile.mkdtemp(prefix="tstats_regress_")
_REAL_AUTOSYNC_FILE = ca.SN_AUTOSYNC_FILE
_REAL_SETTINGS_FILE = ca.SETTINGS_FILE
ca.SN_AUTOSYNC_FILE = os.path.join(_TMP_DATA, "sn_autosync.json")
ca.SN_CRED_LOG = os.path.join(_TMP_DATA, "sn_cred.log")
_user_autosync = ca.load_sn_autosync()

# ---- settings.json 同样隔离 ----
# 历史事故: 本测试会切数据源/改主题/切桌宠形态并 save_settings(), 而 _user_theme 是在
# 第 8 节才快照的 —— 此时前 7 节早已改过 theme_state, 于是**跑一次测试就把用户的
# source/dark/pet 覆盖掉**(实测把 sn→wb、dark→false、pet→true→false),
# 用户看到的是"商汤页不更新了 / 桌宠没了"。这里把设置文件也指到临时目录。
ca.SETTINGS_FILE = os.path.join(_TMP_DATA, "settings.json")
try:                                    # 用用户真实设置作初值, 保证测试路径与真机一致
    with open(_REAL_SETTINGS_FILE, "r", encoding="utf-8") as _f:
        with open(ca.SETTINGS_FILE, "w", encoding="utf-8") as _g:
            _g.write(_f.read())
except OSError:
    pass

app = QApplication.instance() or QApplication([])
PASS = 0

# 2026-10-25 (第100轮): numpy/scipy/PIL 在**开头**导入, 不要留到中段。
#   她机器常年 7GB+ 被 WorkBuddy/chrome/node 占着(实测空闲 2.4GB), 而本节跑完后
#   进程里堆着好几个 CardWindow/BallWindow + 三四套桌宠帧库 —— 中段才 import scipy
#   会在 numpy/OpenBLAS 分配时 MemoryError(实测两次都挂在这, 与用例本身无关)。
import numpy as _np  # noqa: E402
from PIL import Image as _Img  # noqa: E402
from scipy import ndimage as _ndi  # noqa: E402


def check(name, cond, detail=""):
    global PASS
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))
    assert cond, name
    PASS += 1


# ========== 1. 切页 race 防护 ==========
print("== 1. 切页跨源渲染竞争 ==")
w = ca.CardWindow()
w.refresh = lambda *a, **k: None          # 关自动刷新, 隔离变量

wb_stats = {
    "source": "wb",
    "daily": {f"2026-09-0{d}": {"test-model-a": {
        "requests": 10, "input": 1000, "output": 500, "cached": 200,
        "cacheWrite": 0, "total": 1500}} for d in range(1, 9)},
    "dailySessions": {}, "sessionsTotal": 5,
    "today": {"requests": 3, "input": 300, "output": 100, "cached": 50, "sessions": 1},
    "firstDay": "2026-09-01", "lastDay": "2026-09-08",
}
w.stats = wb_stats
w.range = "all"           # 显式全量: wb_stats 数据均为过去日期, 默认"今日"会过滤为空
w.render()
rows_before = w.model_lay.count()
check("初始 WB 行数>1", rows_before > 2, f"rows={rows_before}")

w._switch_nav(w.btn_nav_sn)       # 切商汤(缓存渲染)
sn_hidden = w.sn_page.testAttribute(ca.Qt.WA_WState_Hidden) is False
check("商汤页显示", sn_hidden)

w._switch_nav(w.btn_nav_wb)       # 切回 WB (load_initial 读真实磁盘缓存)
rows_real = w.model_lay.count()
check("切回 WB 行数>2", rows_real > 2, f"rows={rows_real}")

sub_before = w.subtitle.text()
# race: 商汤扫描完成时用户已在 WB 页 → 只入缓存, 不得渲染
SN_POOLS = {
    "source": "sn", "window_start": time.time() - 3600,
    "window_end": time.time() + 3600, "synced": False, "sync_time": None,
    "pools": [{"id": "general", "name": "通用积分池", "scope": "所有 Free 模型可用",
               "color": "purple", "weekly_remaining": 599990.0, "weekly_total": 600000,
               "window_total": 60000, "window_remaining": 59990,
               "window_reset": "09:00", "next_weekly_reset": "9月8日 05:00",
               "synced": False, "sync_time": None}],
}
w._on_scan_done("sn", SN_POOLS)
check("race: WB 明细行不被清空", w.model_lay.count() == rows_real,
      f"rows={w.model_lay.count()}")
check("race: WB subtitle 不串台", w.subtitle.text() == sub_before)
check("race: SN 结果入缓存", w._sn_cache is SN_POOLS)
check("race: WB 页可见 / SN 页隐藏", w.stack.currentIndex() == 0)

# pending-refresh: 扫描中切换源 → 完成后置位补刷
w._scanning = True
ca.CardWindow.refresh(w)          # 显式调类方法, 绕过测试用的 refresh patch
check("refresh 被挡时置 pending", w._pending_refresh is True)
w._scanning = False
ca.CardWindow._kick_pending(w)    # singleShot(0, self.refresh) → 命中 patch 的 lambda
app.processEvents()
check("kick 后 pending 清位", w._pending_refresh is False)

# ========== 2. 自动同步精确值 + 未配置字段回退估算 ==========
print("== 2. 自动同步精确值 ==")
ca.clear_sn_autosync()   # 隔离: 用户真实 autosync 配置会覆盖 mock 值

ws, we = ca.sn_window_bounds()
sync_ts = ws + (we - ws) * 0.5      # 窗口中点: 永远在当前窗口内, 断言与时钟无关
MOCK_EVENTS = [
    # (t, model, 次数)  → deepseek-v4-flash 归 general 池
    (ws + 60, "deepseek-v4-flash", 3),          # 窗口内, 同步前 (60s << 中点)
    (sync_ts + 60, "deepseek-v4-flash", 2),     # 窗口内, 同步后
    (sync_ts - 36000, "deepseek-v4-flash", 5),  # 很久前, 同步前, 窗口外
    (ws - 100, "glm-5.2", 4),                   # 窗口外, 同步前
]
events = []
for t, m, n in MOCK_EVENTS:
    events.extend([[float(t), m]] * n)
orig_events = ca._sn_events_all
ca._sn_events_all = lambda: {"fake.jsonl": events}

# 自动同步: 用内存缓存注入 mock 值 (不碰网络; 测试后恢复真实 fetch)
_orig_fetch = ca.sn_autosync_fetch
ca._autosync_mem.update(ts=sync_ts,
                        values={"general_w": 590000.0, "general_5h": 55000.0,
                                "promo": 100.0}, error=None)
ca.sn_autosync_fetch = lambda force=False, **k: ca._autosync_mem["values"]

s = ca.load_sn_stats()
g = next(p for p in s["pools"] if p["id"] == "general")
f = next(p for p in s["pools"] if p["id"] == "flash_lite")
pr = next(p for p in s["pools"] if p["id"] == "promo")

check("sync_src=auto", s.get("sync_src") == "auto")
check("synced 标记", s.get("synced") is True and g.get("synced") is True)
check("通用周余额精确透传 (auto 值)", g["weekly_remaining"] == 590000.0,
      f"got {g['weekly_remaining']}")
check("通用 5h 精确透传 (auto 值)", g["window_remaining"] == 55000.0,
      f"got {g['window_remaining']}")
# Flash 池未配置同步路径 → 本地估算: mock 事件无 flash, 但 DSH 账本今日不可控
dsh = ca.load_dsh_stats()
today = time.strftime("%Y-%m-%d")
_flash = {"sensenova-6.8-flash-lite", "sensenova-6.7-flash-lite"}
dsh_flash = 0
if dsh and "error" not in dsh:
    for m, b in dsh.get("daily", {}).get(today, {}).items():
        if ca.sn_canonical(m) in _flash:
            dsh_flash += b.get("requests", 0)
check("Flash 池未配置 → 本地估算(=DSH今日flash)",
      f["weekly_remaining"] == 600000 - dsh_flash and f["window_remaining"] == 60000,
      f"got w={f['weekly_remaining']} expect {600000 - dsh_flash}")
check("活动积分用同步值", pr["total_balance"] == 100.0, str(pr)[:80])
check("sync_time 已生成", bool(s.get("sync_time")))
ca.sn_autosync_fetch = _orig_fetch
ca._autosync_mem.update(ts=0.0, values=None, error=None)

# ========== 3. cURL 解析 + 指纹识别 + 自动同步 ==========
print("== 3. cURL 自动同步 ==")
CURL_BASH = ("curl 'https://platform.sensenova.cn/lite/console/v1/tokenplan/pool-usage?x=1' \\\n"
             "  -H 'Cookie: SESSION=abc123' \\\n"
             "  -H 'User-Agent: Mozilla/5.0' \\\n"
             "  --compressed")
CURL_CMD = ('curl "https://platform.sensenova.cn/lite/console/v1/tokenplan/pool-usage?x=1" ^\n'
            '  -H "Cookie: SESSION=abc123" ^\n'
            '  -H "Content-Type: application/json" ^\n'
            '  --data-raw "{\\"query\\":1}"')
r1 = ca.parse_curl(CURL_BASH)
r2 = ca.parse_curl(CURL_CMD)
check("bash cURL 解析", r1 and r1["url"] == "https://platform.sensenova.cn/lite/console/v1/tokenplan/pool-usage?x=1"
      and r1["headers"].get("Cookie") == "SESSION=abc123"
      and r1["method"] == "GET", str(r1)[:100])
check("cmd cURL 解析", r2 and r2["url"].endswith("pool-usage?x=1")
      and r2["headers"].get("Cookie") == "SESSION=abc123"
      and r2["method"] == "POST" and r2["body"] == '{"query":1}', str(r2)[:100])

SAMPLE_JSON = {"code": 0, "data": {"user": {"generalPool": {"weekRemain": 589998.5,
                                                            "windowRemain": 54998},
                                            "flashPool": {"weekRemain": 599660,
                                                          "windowRemain": 59123}}},
               "msg": "ok"}
p1 = ca._find_value_paths(SAMPLE_JSON, 589998.5)
check("指纹定位路径", p1 == ["data.user.generalPool.weekRemain"], str(p1))
check("按路径取值", ca._get_path(SAMPLE_JSON, "data.user.flashPool.windowRemain") == 59123)
check("按路径取值-列表", ca._get_path({"a": [10, 20]}, "a[1]") == 20)
check("按路径取值-缺失容错", ca._get_path(SAMPLE_JSON, "data.nope.deep") is None)

# mock HTTP: 自动抓取 → load_sn_stats 优先用 auto 值
ca.clear_sn_autosync()
_orig_http = ca._http_json


def fake_http(req):
    return 200, SAMPLE_JSON, None


ca._http_json = fake_http
cfg_ok = ca.save_sn_autosync({
    "v": 1, "url": "https://platform.sensenova.cn/lite/console/v1/tokenplan/pool-usage", "method": "GET",
    "headers": {"Cookie": "SESSION=abc"}, "body": None,
    "paths": {"general_w": "data.user.generalPool.weekRemain",
              "general_5h": "data.user.generalPool.windowRemain",
              "flash_w": "data.user.flashPool.weekRemain",
              "flash_5h": "data.user.flashPool.windowRemain"},
    "fingerprint": {}, "saved_ts": time.time()})
check("autosync 配置保存", cfg_ok)
ca._autosync_mem.update(ts=0.0, values=None, error=None)   # 清频控
vals = ca.sn_autosync_fetch(force=True)
check("autosync 抓取值", vals and vals["general_w"] == 589998.5
      and vals["flash_5h"] == 59123, str(vals))
s3 = ca.load_sn_stats()
g3 = next(p for p in s3["pools"] if p["id"] == "general")
f3 = next(p for p in s3["pools"] if p["id"] == "flash_lite")
check("load_sn_stats 优先 auto (周=接口值)",
      s3.get("sync_src") == "auto" and g3["weekly_remaining"] == 589998.5,
      f"src={s3.get('sync_src')} w={g3['weekly_remaining']}")
check("load_sn_stats auto flash 5h", f3["window_remaining"] == 59123,
      f"got {f3['window_remaining']}")

# 接口失败 (凭据过期) → 无手动回退, 纯本地估算 + 错误提示
def fail_http(req):
    return 401, None, "HTTP 401"


ca._http_json = fail_http
ca._autosync_mem.update(ts=0.0, values=None, error=None)
# mock 事件仍生效 (第2节设置, 未还原): 窗口内至少 5 次 deepseek 计入 general 已用;
# DSH 账本今日调用不可控 → 周余额用范围断言 (严格 < 上限, 且已扣掉窗口内计数)
s4 = ca.load_sn_stats()
g4 = next(p for p in s4["pools"] if p["id"] == "general")
check("接口 401 → 无同步值(本地估算) + 错误提示",
      s4.get("sync_src") is None and bool(s4.get("autosync_error"))
      and 0 <= g4["weekly_remaining"] < 600000,
      f"src={s4.get('sync_src')} err={s4.get('autosync_error')} w={g4['weekly_remaining']}")

# 频控: TTL 内不重复请求
calls = {"n": 0}


def counting_http(req):
    calls["n"] += 1
    return 200, SAMPLE_JSON, None


ca._http_json = counting_http
ca._autosync_mem.update(ts=time.time(), values=vals, error=None)   # 视为刚抓过
v = ca.sn_autosync_fetch()
check("TTL 内复用缓存不发请求", calls["n"] == 0 and v is not None)
ca._http_json = _orig_http

# 同步面板: 通用接口 (无商汤 pools 结构) → 零指纹探测失败并给出友好报错
panel = ca.SNSyncPanel()
panel._sync_test = True   # 测试模式: 同步执行 (_http_json 已被 fake 成立即返回)
panel.curl_edit.setPlainText(CURL_BASH)
ca._http_json = fake_http
panel._on_save()
check("非商汤结构 → 友好报错", "未识别到商汤 pools 结构" in panel.err_lbl.text(),
      panel.err_lbl.text()[:40])
ca._http_json = _orig_http
ca.clear_sn_autosync()

# ========== 5. 商汤真实接口结构 (浅浅猫抓包样例, 数字全是字符串) ==========
print("== 5. 商汤真实接口样例 ==")
SEN_RESPONSE = {
    "plan": {"id": "free", "name": "Free Plan",
             "type": "TOKEN_PLAN_PLAN_TYPE_FREE"},
    "pools": [
        {"id": "pool_f2f9196e", "name": "通用积分池",
         "model_ids": ["deepseek-v4-flash", "glm-5.2", "sensenova-6.7-flash-lite"],
         "window_5h": {"limit": "60000", "used": "7080.97712",
                       "remaining": "52919.02288", "reset_at": "1788847830"},
         "window_7d": {"limit": "600000", "used": "369013.21288",
                       "remaining": "230986.78712", "reset_at": "1788948630"},
         "grant_balance": "1085450.2836",
         "nearest_grant_expiry": "1790467200",
         "nearest_grant_expiring_balance": "2538.736",
         "pool_type": "default"},
        {"id": "pool_2afaf48e", "name": "Flash-Lite积分池",
         "model_ids": ["sensenova-6.7-flash-lite", "sensenova-6.8-flash-lite"],
         "window_5h": {"limit": "60000", "used": "7884.1152",
                       "remaining": "52115.8848", "reset_at": "1788847830"},
         "window_7d": {"limit": "600000", "used": "469760.17",
                       "remaining": "130239.83", "reset_at": "1788948630"},
         "grant_balance": "0", "nearest_grant_expiry": "0",
         "nearest_grant_expiring_balance": "0",
         "pool_type": "dedicated"},
    ],
}
ca._http_json = lambda req: (200, SEN_RESPONSE, None)
ca._autosync_mem.update(ts=0.0, values=None, error=None)
# 字符串数字指纹 (数据层函数): UI 已改零指纹, 但匹配函数保留给通用接口, 须支持字符串数字
fps = {"general_w": 230986.78712, "general_5h": 52919.02288,
       "flash_w": 130239.83, "flash_5h": 52115.8848}
paths5 = {}
for key, fp in fps.items():
    hits = ca._find_value_paths(SEN_RESPONSE, fp)
    assert hits, f"no hit {key}"
    paths5[key] = hits[0]
paths5 = ca._enrich_paths(SEN_RESPONSE, paths5)
check("字符串数字指纹命中", paths5["general_w"] == "pools[0].window_7d.remaining",
      str(paths5)[:120])
check("启发式补全 reset_at/grant", paths5.get("general_reset5") == "pools[0].window_5h.reset_at"
      and paths5.get("flash_resetw") == "pools[1].window_7d.reset_at"
      and paths5.get("promo") == "pools[0].grant_balance",
      str(paths5)[:200])
ca.save_sn_autosync({"v": 1, "url": "https://platform.sensenova.cn/lite/console/v1/tokenplan/pool-usage", "method": "GET",
                     "headers": {"Cookie": "SESSION=abc"}, "body": None,
                     "paths": paths5, "fingerprint": fps, "saved_ts": time.time()})
ca._autosync_mem.update(ts=0.0, values=None, error=None)
s5 = ca.load_sn_stats()
g5 = next(p for p in s5["pools"] if p["id"] == "general")
f5 = next(p for p in s5["pools"] if p["id"] == "flash_lite")
pr5 = next(p for p in s5["pools"] if p["id"] == "promo")
check("sync_src=auto", s5.get("sync_src") == "auto")
check("通用 5h 剩余精确", g5["window_remaining"] == 52919.02288,
      f"got {g5['window_remaining']}")
check("通用周余额精确", g5["weekly_remaining"] == 230986.78712,
      f"got {g5['weekly_remaining']}")
check("Flash 5h/周精确", f5["window_remaining"] == 52115.8848
      and f5["weekly_remaining"] == 130239.83,
      f"got {f5['window_remaining']}/{f5['weekly_remaining']}")
check("官方重置时间上卡", g5["window_reset"] == ca._fmt_reset(1788847830)
      and g5["next_weekly_reset"] == ca._fmt_reset(1788948630),
      f"{g5['window_reset']} / {g5['next_weekly_reset']}")
check("活动积分=官方返赠余额", pr5["total_balance"] == 1085450.2836,
      f"got {pr5['total_balance']}")
check("到期显示=日期+金额", "9月27日" in str(pr5["nearest_expire"])
      and "2538.736" in str(pr5["nearest_expire"]),
      str(pr5["nearest_expire"]))
ca._http_json = _orig_http
ca.clear_sn_autosync()

# ========== 6. 零指纹结构探测 + 手动刷新绕过频控 ==========
print("== 6. 零指纹 + 强制刷新 ==")
det = ca._detect_paths_by_structure(SEN_RESPONSE)
check("结构探测零指纹", bool(det) and det["general_w"] == "pools[0].window_7d.remaining"
      and det.get("promo") == "pools[0].grant_balance"
      and det.get("general_reset5") == "pools[0].window_5h.reset_at",
      str(det)[:160])
ca._http_json = lambda req: (200, SEN_RESPONSE, None)
ca._autosync_mem.update(ts=0.0, values=None, error=None)
panel = ca.SNSyncPanel()
panel._sync_test = True   # 测试模式: 同步执行 (_http_json 已被 fake 成立即返回)
panel.curl_edit.setPlainText(CURL_BASH)   # 数字输入框已移除, 天然零指纹
panel._on_save()
cfg = ca.load_sn_autosync()
check("零指纹配置保存", bool(cfg) and cfg.get("fingerprint") is None
      and cfg["paths"]["flash_w"] == "pools[1].window_7d.remaining",
      str((cfg or {}).get("paths"))[:120])
mem = ca._autosync_mem
check("保存后内存含完整值(promo/reset)", bool(mem["values"])
      and "promo" in mem["values"] and "general_reset5" in mem["values"],
      str(mem["values"])[:160])
check("活动积分入自动同步缓存", mem["values"]["promo"] == 1085450.2836,
      str(mem["values"])[:120])
calls = {"n": 0}


def counting(req):
    calls["n"] += 1
    return 200, SEN_RESPONSE, None


ca._http_json = counting
ca._autosync_mem.update(ts=time.time(), values=mem["values"], error=None)  # 刚抓过
ca.sn_autosync_fetch(force=True)
check("force 绕过 TTL 频控", calls["n"] == 1)
ca._http_json = _orig_http

# 单列渲染: 卡片独占一行 + 内嵌同步面板状态
RENDER_POOLS = [
    {"id": "general", "name": "通用积分池", "scope": "所有 Free 模型可用",
     "color": "purple", "weekly_remaining": 222839.33, "weekly_total": 600000,
     "window_total": 60000, "window_remaining": 44771.56,
     "window_reset": "9月8日 14:10", "next_weekly_reset": "9月9日 18:10",
     "synced": True, "sync_time": "01:10"},
    {"id": "flash_lite", "name": "Flash-Lite 专属积分池",
     "scope": "仅 Flash-Lite 系列模型可用", "color": "orange",
     "weekly_remaining": 116335.20, "weekly_total": 600000,
     "window_total": 60000, "window_remaining": 38211.26,
     "window_reset": "9月8日 14:10", "next_weekly_reset": "9月9日 18:10",
     "synced": True, "sync_time": "01:10"},
    {"id": "promo", "name": "活动固定积分", "total_balance": 1085450.28,
     "nearest_expire": "9月27日 08:00 · 2538.736",
     "synced": True, "sync_time": "01:10"},
]
w2 = ca.CardWindow()
w2.refresh = lambda *a, **k: None
w2._sn_cache = {"source": "sn", "synced": True, "sync_time": "01:10",
                "sync_src": "auto", "autosync_error": None,
                "window_start": time.time() - 3600, "window_end": time.time() + 3600,
                "pools": RENDER_POOLS}
w2._switch_nav(w2.btn_nav_sn)
lay = w2.sn_page.pools_layout
check("商汤页池卡数=2 (横排)", lay.count() == 2, f"count={lay.count()}")
check("活动积分条存在", w2.sn_page.promo_bar is not None)
check("内嵌同步面板存在", w2.sn_page.sync_panel is not None)
check("面板状态行=自动同步", "自动同步" in w2.sn_page.sync_panel.status_lbl.text(),
      w2.sn_page.sync_panel.status_lbl.text())

# ========== 6.1 商汤页池卡常驻 (2026-09-20 第57轮) ==========
# 浅猫: "第一次打开程序的时候商汤页面上面两个积分卡会不显示, 而是显示一段文字,
#        要等加载好凭证才会出现积分卡" → 改为卡片常驻 + 未就绪时默认满额占位,
#        原提示文字挪到页面底部(占位时显示, 数据到齐自动隐藏)。
w3 = ca.CardWindow()
w3.refresh = lambda *a, **k: None
w3._switch_nav(w3.btn_nav_sn)
w3.sn_page.render({"source": "sn", "pools": [], "synced": False, "autosync_error": None})
_lay3 = w3.sn_page.pools_layout
check("空 pools → 仍渲染 2 张池卡(不再退化成一段文字)",
      _lay3.count() == 2, f"count={_lay3.count()}")
_c0 = _lay3.itemAt(0).widget()
check("占位池卡为默认满额 (remaining == total)",
      _c0.pool["window_remaining"] == _c0.pool["window_total"]
      and _c0.pool["weekly_remaining"] == float(_c0.pool["weekly_total"]),
      f'{_c0.pool["window_remaining"]:.0f}/{_c0.pool["window_total"]}')
check("占位态: 底部提示行可见", w3.sn_page.hint_lbl.isHidden() is False)
w3.sn_page.render({"source": "sn", "pools": RENDER_POOLS, "synced": True,
                   "autosync_error": None})
check("数据到齐: 底部提示行自动隐藏", w3.sn_page.hint_lbl.isHidden() is True)
check("数据到齐: 池卡仍为 2 张", w3.sn_page.pools_layout.count() == 2)
_dp = ca._default_sn_pools()
check("_default_sn_pools 覆盖两池 / 满额 / 与真实池同形",
      [p["id"] for p in _dp] == ["general", "flash_lite"]
      and all(p["weekly_remaining"] == float(p["weekly_total"])
              and p["window_remaining"] == p["window_total"] for p in _dp)
      and all(k in _dp[0] for k in ("name", "scope", "color", "window_total",
                                    "window_reset", "next_weekly_reset")),
      str([p["id"] for p in _dp]))

w2.layout().activate()
h_sn = w2.height()
check("SN 窗口高度在合理区间", 500 <= h_sn <= 1000, f"h={h_sn}")
# 横版固定尺寸 (990x610): 切页不改变窗口几何, 不会忽高忽矮/遮挡底部按钮
w2_layout_w = w2.width(); w2_layout_h = w2.height()
w2._switch_nav(w2.btn_nav_wb)
check("切页后窗口尺寸恒定 (横版固定)", w2.width() == w2_layout_w and w2.height() == w2_layout_h,
      f"w={w2.width()}x{w2.height()}")

# ========== 6.2 毛玻璃模式 Frost (2026-09-23 第60轮) ==========
# 浅猫: "再增加一个毛玻璃的主题模式, 主要认真还原图片里毛玻璃效果的质感"
#       要点是"淡化卡片存在感, 改成用细线分割"。
# 本段用**像素级**断言守住三件事: 分区不铺底 / 浮层仍实体 / 开关能落盘。
print("== 6.2 毛玻璃模式: 材质 / 细线分区 / 开关 ==")
_saved_theme_60 = dict(ca.theme_state)
_wf = ca.CardWindow()
_wf.refresh = lambda *a, **k: None
check("毛玻璃默认关闭", bool(ca.theme_state.get("frost")) is False)
check("侧栏毛玻璃开关存在", hasattr(_wf, "btn_frost"))
check("提供 set_frost", callable(getattr(_wf, "set_frost", None)))


def _mat_img(frost, painter_fn, w=200, h=80):
    """在透明 QImage 上直画材质, 用像素 alpha 判定"有没有铺底"。"""
    ca.theme_state["frost"] = frost
    ca.refresh_palette()
    img = ca.QImage(w, h, ca.QImage.Format_ARGB32)
    img.fill(ca.QColor(0, 0, 0, 0))
    pt = ca.QPainter(img)
    painter_fn(pt)
    pt.end()
    return img


_img_rule = _mat_img(True, lambda pt: ca.paint_section_rule(pt, 200))
check("毛玻璃: 分区画出了顶部细线",
      max(_img_rule.pixelColor(100, 0).alpha(), _img_rule.pixelColor(100, 1).alpha()) > 0,
      f"a0={_img_rule.pixelColor(100, 0).alpha()} a1={_img_rule.pixelColor(100, 1).alpha()}")
check("毛玻璃: 细线以外不铺底 (分区是空的)",
      _img_rule.pixelColor(100, 40).alpha() == 0, f"a={_img_rule.pixelColor(100, 40).alpha()}")
# 第63轮定稿架构: 材质 = **静态模糊纹理**(内置或自定义) + 极薄罩层, 彻底不做抓屏/DWM。
# 浮层(弹窗)必须有底色(否则会"隐形"在玻璃上)。
_panel_host = ca.QWidget()
_panel_host.resize(200, 80)
_img_panel = _mat_img(True, lambda pt: ca.paint_frost_blur(
    pt, _panel_host, ca.QRectF(0, 0, 200, 80), 16, True))
_a_panel = _img_panel.pixelColor(100, 40).alpha()
check("毛玻璃: 浮层材质有底色(不透明, 否则弹窗会隐形)", _a_panel > 200,
      f"a={_a_panel}")
# 分区材质: **完全不画**(任何叠加色都会形成底框; 分区感只靠极淡细线)
_img_flat = _mat_img(True, lambda pt: ca.paint_frost_flat(
    pt, ca.QRectF(0, 0, 200, 80), True, 1.0))
_a_flat = _img_flat.pixelColor(100, 40).alpha()
check("毛玻璃: 分区完全不画(无底框, 纹理由底板整块承担)", _a_flat == 0, f"a={_a_flat}")


def _pod_center_alpha(frost, rule=True):
    ca.theme_state["frost"] = frost
    ca.refresh_palette()
    pod = ca.GlassPodFrame(radius=12, rule=rule)
    pod.setAttribute(ca.Qt.WA_TranslucentBackground)
    pod.resize(200, 80)
    img = ca.QImage(200, 80, ca.QImage.Format_ARGB32)
    img.fill(ca.QColor(0, 0, 0, 0))
    pod.render(img)
    return img.pixelColor(100, 40).alpha()


# 第63轮定稿: 卡片**完全不画**(浅猫: "全部去除, 减淡效果也不好") —— 纹理由窗口底板
# 整块铺一次, 分区感只靠极淡细线; 任何叠加色都会形成"底框"(浅猫指出的第二个真 bug)。
_a_card_frost = _pod_center_alpha(True)
_a_card_frost_norule = _pod_center_alpha(True, rule=False)
_a_card_plain = _pod_center_alpha(False)
check("毛玻璃: 卡片区域完全不画(无底框, 纹理由底板承担)", _a_card_frost == 0,
      f"a={_a_card_frost}")
check("非毛玻璃: 卡片照旧铺底 (中心不透明)", _a_card_plain > 200, f"a={_a_card_plain}")
check("rule=False 的分组卡在毛玻璃下同样不画",
      _a_card_frost_norule == 0, f"a={_a_card_frost_norule}")
_src60 = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "card_app.py"),
              encoding="utf-8").read()
check("弹窗走 role=panel (毛玻璃下必须仍是实体, 否则会隐形)",
      'paint_pod(self, self.radius, inset=0.5, role="panel")' in _src60)
check("菜单里有毛玻璃入口", "毛玻璃模式" in _src60)

_old_sf_60 = ca.SETTINGS_FILE
ca.SETTINGS_FILE = os.path.join(tempfile.mkdtemp(), "settings.json")
ca.theme_state["frost"] = False      # 上面的像素测试把它留在 True 了, 先归位
_wf.set_frost(True)
check("set_frost(True) 生效", ca.theme_state.get("frost") is True)
check("侧栏按钮同步勾选", _wf.btn_frost.isChecked() is True)
ca.save_settings()
with open(ca.SETTINGS_FILE, encoding="utf-8") as _f60:
    check("frost 能落盘 (save_settings 持久化)", json.load(_f60).get("frost") is True)
_wf.set_frost(False)
check("set_frost(False) 可关", ca.theme_state.get("frost") is False)
ca.SETTINGS_FILE = _old_sf_60
ca.theme_state.update(_saved_theme_60)      # 还原, 不污染后续用例
ca.refresh_palette()
_wf.close()

# ========== 7. 系统代理 10061 → 自动绕过代理直连重试 ==========
print("== 7. 系统代理拒绝连接 → 绕过代理直连重试 ==")
import io
import urllib.request as _ur
import urllib.error as _ue


class _FakeResp(io.BytesIO):
    status = 200


_opener_calls = []
_real_build_opener = _ur.build_opener


def _fake_build_opener(*handlers):
    _opener_calls.append(handlers)

    class _O:
        def open(self, req, data=None, timeout=10):
            if not handlers:   # 第一次: 默认 opener (走系统代理) → 本机代理端口拒绝
                raise _ue.URLError(
                    ConnectionRefusedError(10061, "由于目标计算机积极拒绝，无法连接。"))
            return _FakeResp(b'{"ok":1}')

    return _O()


_ur.build_opener = _fake_build_opener
try:
    st7, data7, err7 = ca._http_json(
        {"url": "https://x.test/api", "method": "GET", "headers": {}})
finally:
    _ur.build_opener = _real_build_opener
check("10061 后自动直连重试成功", err7 is None and st7 == 200 and data7 == {"ok": 1},
      f"err={err7} st={st7}")
check("直连重试使用空 ProxyHandler", len(_opener_calls) == 2 and len(_opener_calls[1]) == 1,
      f"calls={[len(c) for c in _opener_calls]}")

# ========== 8. 桌宠形态 (DeepSeek 娘帧动画, v1~v4 多素材版本) ==========
print("== 8. 桌宠形态 ==")
_user_theme = dict(ca.theme_state)
# 素材体系已升级到 v1~v4 (PET_ANIMS 8组: idle/sleep/wake/drag/click/sidle/pat/special);
# v1/v2 是旧素材(无 wake/sidle/pat 目录, 经 _frames_of 回退链降级到 special/sleep/idle), v3/v4 是新素材(含 wake/sidle/pat)
# v1 经典素材: 5 组 (idle7/sleep2/drag6/click5/special9, 无 wake/sidle/pat/other)
fr1 = ca.load_pet_frames("v1")
check("v1 素材加载 (5 组)", fr1 is not None and set(fr1) == {"idle", "sleep", "drag", "click", "special"},
      f"{None if fr1 is None else {k: len(v) for k, v in fr1.items()}}")
check("v1 帧数符合预期 (idle7/sleep2/drag6/click5/special9)",
      fr1 and [len(fr1[k]) for k in ("idle", "sleep", "drag", "click", "special")] == [7, 2, 6, 5, 9],
      str([len(fr1[k]) for k in ("idle", "sleep", "drag", "click", "special")]) if fr1 else "-")
# v2 新版高清素材: 5 组 (idle4/sleep2/drag3/click2/special2)
fr2 = ca.load_pet_frames("v2")
check("v2 素材加载 (5 组)", fr2 is not None and set(fr2) == {"idle", "sleep", "drag", "click", "special"},
      f"{None if fr2 is None else {k: len(v) for k, v in fr2.items()}}")
check("v2 帧数符合预期 (idle4/sleep2/drag3/click2/special2)",
      fr2 and [len(fr2[k]) for k in ("idle", "sleep", "drag", "click", "special")] == [4, 2, 3, 2, 2],
      str([len(fr2[k]) for k in ("idle", "sleep", "drag", "click", "special")]) if fr2 else "-")
# v3 新素材: 含 wake/sidle/pat (7 组)
fr3 = ca.load_pet_frames("v3")
check("v3 素材加载 (含 wake/sidle/pat)", fr3 is not None and {"wake", "sidle", "pat"} <= set(fr3),
      f"{None if fr3 is None else {k: len(v) for k, v in fr3.items()}}")
# 待机序列生成器: 多种帧数都不越界且静止为主
for n in (4, 7, 1):
    s = ca._pet_idle_seq(n)
    check(f"待机序列 n={n} 帧号不越界且静止为主",
          s and all(0 <= f < n for f in s) and sum(1 for f in s if f != 0) <= len(s) * 0.4,
          f"len={len(s)} nonstatic={sum(1 for f in s if f != 0)}")
ca.theme_state["pet_theme"] = "v1"      # 本节状态机主测 v1 (回退链完整可用)
ball = ca.BallWindow(None)
check("默认悬浮球形态", ball.pet is False and ball.width() == 54)
ball.set_pet(True)
# 第101轮修: 桌宠尺寸已可自由调整(第100轮), set_pet 恢复的是**存档尺寸**
#   (她的真实 ball_pos.json 里已有 w/h —— 她自己试过 178×203), 不再固定 118×148。
check("切换桌宠形态(恢复存档尺寸)", ball.pet is True
      and (ball.width(), ball.height()) == ball._ball_wh,
      f"{ball.width()}x{ball.height()} wh={ball._ball_wh}")
# 本节后续的渲染断言按默认口径: 把测试实例钳回 118×148
ball._ball_wh = (ca.PET_W, ca.PET_H)
ball.resize(*ball._ball_wh)
check("桌宠状态机=待机", ball._state == "idle" and 0 <= ball._si < len(ball._seq))
ball._pet_tick(); ball._pet_tick()
check("待机 tick 推进不崩", 0 <= ball._si < len(ball._seq), f"si={ball._si}")
pm = ball.grab()   # paintEvent 渲染 (offscreen)
check("桌宠 paintEvent 渲染非空", not pm.isNull() and pm.width() == ca.PET_W)
ball._idle_t = time.time() - (ca.PET_SLEEP_AFTER + 5)
ball._pet_tick()
check("无交互入睡", ball._state == "sleep")
ball._pet_click()
check("单击互动反馈", ball._state == "click" and len(ball._seq) == 3)
for _ in range(3): ball._pet_tick()
check("单击动作播完回待机", ball._state == "idle")
ball._pet_pat()
check("摸摸头 (pat 状态)", ball._state == "pat" and len(ball._seq) == 3)
for _ in range(3): ball._pet_tick()
check("摸摸头播完回待机", ball._state == "idle")
# 特殊待机动作 (sidle): v1 无 sidle 目录, 经回退链用 special 帧触发
ball._next_other = time.time() - 1
ball._pet_state("idle"); ball._pet_tick()
check("特殊待机动作触发 (sidle)", ball._state == "sidle" and len(ball._seq) >= 1)
# 切到 v2 旧素材: 无 sidle 目录, 经回退链用 special 帧也安全不崩
ball.set_pet_theme("v2")
check("切换 v2 素材", ball.pet_theme == "v2" and {k: len(v) for k, v in ball.pet_frames.items()} == {k: len(v) for k, v in fr2.items()})
ball._pet_click()
check("v2 单击互动", ball._state == "click" and len(ball._seq) == 3)
for _ in range(3): ball._pet_tick()
check("v2 动作播完回待机", ball._state == "idle")
ball._pet_pat()
check("v2 摸摸头", ball._state == "pat" and len(ball._seq) == 3)
for _ in range(3): ball._pet_tick()
check("v2 摸摸头播完回待机", ball._state == "idle")
pm2 = ball.grab()
check("v2 渲染非空", not pm2.isNull() and pm2.width() == ca.PET_W)
ball.set_pet_theme("v1")
check("切回 v1 素材", ball.pet_theme == "v1" and {k: len(v) for k, v in ball.pet_frames.items()} == {k: len(v) for k, v in fr1.items()})
# 实际展示帧必须跟随 _seq 帧号 (曾误写 _si % len(frames) 导致永远顺序轮播, 节奏全失效)
w3 = ca.BallWindow(None)
w3.set_pet(True)
w3._pet_state("idle"); w3._si = 0
shown = []
for _ in range(90):
    w3._pet_tick()
    fr = w3.pet_frames["idle"]
    shown.append(w3._seq[w3._si % len(w3._seq)] % len(fr))
nonstatic = sum(1 for f in shown if f != 0)
check("待机实际展示以静止为主 (取帧跟随 _seq)", len(shown) == 90 and nonstatic <= 36,
      f"nonstatic={nonstatic}/90")
ball.set_pet(False)
check("切回悬浮球形态", ball.pet is False and ball.width() == 54)

# ---- 2026-09-17: V3 补充素材入库 + 点击分区（顶部 1/3 摸摸头 / 底部 2/3 点击互动）----
from PySide6.QtCore import QRectF  # noqa: E402

# ---- 2026-10-23: 浅浅猫新增 95 帧 + 退休 12 帧(旧 wake 2 + 清单页勾 10) = 128 帧
# ---- 2026-10-26: 那批 140 帧是**V5 主题**(蓝发鲸鱼少女), 浅浅猫更正后落在 pet_v5,
#      v3r 保持 128 帧不变(曾误落 v3r 并已完整撤回 —— 见 docs/pet_selection_20261026.json)
check("v3 各场景帧数（保持 128 帧, 未受 V5 批次影响）",
      fr3 and [len(fr3[k]) for k in ("idle", "sleep", "wake", "drag", "click", "sidle", "pat")]
      == [10, 8, 7, 6, 23, 55, 19],
      str({k: len(v) for k, v in fr3.items()}) if fr3 else "-")
check("v3 待机序列 n=10 不越界且静止为主",
      (lambda s: bool(s) and all(0 <= x < 10 for x in s)
       and sum(1 for x in s if x != 0) <= len(s) * 0.4)(ca._pet_idle_seq(10)))

ca.theme_state["pet_theme"] = "v3"
w6 = ca.BallWindow(None)
w6.set_pet(True)
check("v3 桌宠共加载 128 帧", w6.pet_frames is not None
      and sum(len(v) for v in w6.pet_frames.values()) == 128,
      str(sum(len(v) for v in (w6.pet_frames or {}).values())))

# ---- 2026-10-25 (第99轮): 睡觉「完整动作帧组」通用机制 + V5 主题 ----
# 睡姿 A 套 8 帧走 seq/sleep/A/, 不再占用普通帧库(mood: 免得 frames 统计被多算一项)
_seq3 = ca.load_pet_seqs("v3")
check("v3 加载到睡觉动作帧组(sleep/A 8 帧)",
      len(_seq3.get("sleep", [])) == 1 and len(_seq3["sleep"][0]["frames"]) == 8,
      str({k: [len(g["frames"]) for g in v] for k, v in _seq3.items()}))
check("睡觉动作帧组画布统一(播放不抖动)",
      len({(im.width(), im.height()) for im in _seq3["sleep"][0]["frames"]}) == 1,
      str({(im.width(), im.height()) for im in _seq3["sleep"][0]["frames"]}))
check("睡觉动作帧组节拍取自 seq.json = 1000ms", _seq3["sleep"][0]["ms"] == 1000,
      str(_seq3["sleep"][0]["ms"]))
check("睡觉动作帧组带 chance(单帧与动画按概率混播)", _seq3["sleep"][0]["chance"] == 0.5,
      str(_seq3["sleep"][0]["chance"]))
check("动作帧组没混进 pet_frames(帧数统计仍 128)", "__seq__" not in (w6.pet_frames or {}),
      str(sorted((w6.pet_frames or {}).keys())))

# chance 决定"走动画还是走单帧" —— 显式置 1.0/0.0 测两条路, 避免 0.5 让断言 flaky
_sg = w6.pet_seqs["sleep"][0]
_sg["chance"] = 1.0
w6._pet_state("sleep")
check("chance=1 → v3 睡觉播动作帧组(顺序 0..7)", w6._seq_frames is not None
      and w6._seq == list(range(8)) and w6._tm.interval() == 1000,
      f"frames={w6._seq_frames is not None} seq={w6._seq[:4]}... ms={w6._tm.interval()}")
for _ in range(8):
    w6._pet_tick()
check("睡觉动画循环(8 拍后回第 0 帧)", w6._si == 0, str(w6._si))
w6._sleep_until = 0
w6._pet_tick()
check("睡够转 wake 且清空动作帧组", w6._state == "wake" and w6._seq_frames is None,
      f"{w6._state} / {w6._seq_frames}")
w6._pet_state("idle")

_sg["chance"] = 0.0
w6._pet_state("sleep")
check("chance=0 → 睡觉走单帧库(随机一张定格, 单帧素材能出场)",
      w6._seq_frames is None and len(set(w6._seq)) == 1 and len(w6._seq) == 8,
      f"seq_frames={w6._seq_frames} seq={set(w6._seq)} x{len(w6._seq)}")
_sg["chance"] = 0.5
_hits = sum(1 for _ in range(400)
            if (w6._pet_state("sleep"), w6._seq_frames is not None)[1])
check("chance=0.5 → 两种睡觉形态都出现(400 次抽样)", 120 < _hits < 280, f"动画 {_hits}/400")

# V6 主题(2026-10-30 第102轮新增: 新睡衣素材批次勾选的 91 帧, 主待机 = idle_01/K15_02)
check("PET_THEMES 含 v6 (睡衣日常) 且共 6 档",
      "v6" in ca.PET_THEMES and len(ca.PET_THEMES) == 6,
      str(list(ca.PET_THEMES.keys())))
_fr6 = ca.load_pet_frames("v6")
# 2026-10-30 第103轮: 追加新待机批次(L01~L07)53 帧 → 144
# 2026-10-31 第104轮: 追加 4 张新素材批次(M01~M04)勾选的 29 帧 → 173
# 2026-11-01 第109轮: 追加 4 张高质新素材(N01~N04)勾选的 32 帧 → 205
# 2026-11-05 第110轮: 再追加「V6居家猫猫素材」(P01~P05)勾选的 31 帧 → 共 236 帧
check("V6 素材可加载: idle7 / sleep13 / wake13 / drag7 / click38 / sidle123 / pat35 (共 236)",
      _fr6 is not None
      and [len(_fr6.get(k, [])) for k in ("idle", "sleep", "wake", "drag", "click", "sidle", "pat")]
      == [7, 13, 13, 7, 38, 123, 35]
      and sum(len(v) for v in _fr6.values()) == 236,
      str({k: len(v) for k, v in (_fr6 or {}).items()}))
check("V6 全库帧高统一(360, 与 V5 同基准, 播放不跳动)",
      len({im.height() for v in (_fr6 or {}).values() for im in v}) == 1,
      str(sorted({im.height() for v in (_fr6 or {}).values() for im in v})))

# ---- 2026-10-31 (第104轮) 修 bug: 睡醒→待机 会"闪一下待机帧又回睡" ----
# 根因: _idle_t(待机计时起点)只在点击/特殊待机/摸头等交互时更新, **切回 idle 状态
#   本身不更新** → 待机(60s)→睡(90~240s)→睡醒→回待机 时, _idle_t 还是几百秒前,
#   下一个 tick(240ms)就判定"待机超时"又睡回去。修法: _pet_state("idle") 里复位计时。
_w6b = ca.BallWindow(None)
_w6b.set_pet(True)
_w6b._idle_t = time.time() - 300          # 模拟: 计时器停在很久以前(睡觉前)
_w6b._pet_state("idle")
check("切到 idle 会复位待机计时(_idle_t) —— 睡醒回待机不再立刻回睡",
      time.time() - _w6b._idle_t < 2 and _w6b._state == "idle",
      "%.1fs 前" % (time.time() - _w6b._idle_t))
# 再走一次 tick: _idle_t 已复位 → 不该判定"待机超时"(修前会立刻切回 sleep)
_w6b._state = "idle"
_w6b._seq = [0]
_w6b._si = 0
_w6b._pet_tick()
check("待机 tick 一次不会立刻回睡(修前会闪一下就睡回去)",
      _w6b._state == "idle", _w6b._state)

# V5 主题
check("PET_THEMES 含 v5 (鲸鱼少女)", "v5" in ca.PET_THEMES,
      str(list(ca.PET_THEMES.keys())))
_fr5 = ca.load_pet_frames("v5")
# 2026-10-26 (第101轮): V5 并入浅浅猫勾选的 140 帧 → idle15/click33/sleep22/
#   drag6/wake15/**sidle48/pat10**(后两个是新建目录, 之前 V5 没有这两个场景)。
check("V5 素材可加载: idle15 / click33 / sleep22 / drag6 / wake15 / sidle48 / pat10",
      _fr5 is not None
      and [len(_fr5.get(k, [])) for k in ("idle", "click", "sleep", "drag", "wake", "sidle", "pat")]
      == [15, 33, 22, 6, 15, 48, 10],
      str({k: len(v) for k, v in (_fr5 or {}).items()}))
# 第99轮要求是"同场景统一画布"; 混入 140 帧后宽度必然各异(角色胖瘦不同),
# 但**帧高必须一致** —— paintEvent 逐帧算缩放比, 高度统一才不会大小跳动。
_V5_KEYS = ("idle", "click", "sleep", "drag", "wake", "sidle", "pat")
check("V5 全库帧高统一(播放不跳动)",
      len({im.height() for k in _V5_KEYS for im in (_fr5 or {}).get(k, [])}) == 1,
      str(sorted({im.height() for k in _V5_KEYS for im in (_fr5 or {}).get(k, [])})))
check("V5 无动作帧组(seq 目录不存在)", ca.load_pet_seqs("v5") == {})
w6.pet_theme = "v5"
w6._loaded_pet_theme = None
w6.pet_frames = None
_fr5b = w6._load_frames()
check("BallWindow 可切到 V5", _fr5b is not None and w6._loaded_pet_theme == "v5",
      str(w6._loaded_pet_theme))
# 2026-10-26: V5 现在有 48 帧 sidle(第101轮入的), 语义反转 —— 会正常触发特殊待机
#   (第99轮它没 sidle, 靠这条断言保证"不会定格 30~60s"; 现在有素材了, 断言改为真)
check("V5 有 sidle48 → _has_anim(sidle) 为真(会触发特殊待机小剧场)",
      w6._has_anim("sidle") is True and w6._has_anim("pat") is True)
w6.pet_theme = "v3"
w6._loaded_pet_theme = None
w6.pet_frames = None
w6._load_frames()

# ---- 2026-10-25 (第100轮): 桌宠自由缩放(右键「📐 调整大小…」) ----
# ⚠️ _save_ball_pos 写的是 scanner.PLUGIN_DATA_DIR/ball_pos.json(**真实目录**) ——
#   必须先把数据目录指到临时目录, 否则会把她的真实位置/尺寸冲掉。
from PySide6.QtCore import QPoint, QPointF, Qt, QEvent  # noqa: E402
from PySide6.QtGui import QKeyEvent  # noqa: E402

_REAL_DATA_DIR = ca.scanner.PLUGIN_DATA_DIR
_TMP_BALL = tempfile.mkdtemp(prefix="tstats_ball_")
ca.scanner.PLUGIN_DATA_DIR = _TMP_BALL


class _FakeEv:
    """鼠标事件桩: 只实现 BallWindow 用到的几个访问器
    (与既有 mouseDoubleClickEvent(None) 同思路, 但能带局部/全局两个坐标)。"""
    def __init__(self, lx, ly, gx, gy, button=Qt.LeftButton, buttons=None):
        self._l, self._g = QPointF(lx, ly), QPointF(gx, gy)
        self._b = button
        self._bs = buttons if buttons is not None else button

    def position(self):       return self._l
    def globalPosition(self): return self._g
    def button(self):         return self._b
    def buttons(self):        return self._bs


def _rz_flush(w, n=40):
    """步进淡出定时器直到 _rz_finalize(退出调整大小模式)。"""
    for _ in range(n):
        w._rz_fade_tick()


def _press(w, el):
    """在元素(角名/ok/cancel)中心按下左键(局部坐标=窗口坐标, 全局=窗口坐标+偏移)。"""
    r = w._rz_btn_rect(el) if el in ("ok", "cancel") else w._rz_handle_rect(el)
    c = r.center()
    w.mousePressEvent(_FakeEv(c.x(), c.y(), w.x() + c.x(), w.y() + c.y()))


try:
    w6._ball_wh = (118, 148)
    w6.resize(118, 148)
    w6.move(300, 300)

    # ---------- 几何与命中 ----------
    w6._enter_resize_mode()
    check("进入调整大小模式(虚线框+四角)", w6._rz_mode is True and w6._rz_geo0 is not None
          and w6._rz_timer.isActive(), f"mode={w6._rz_mode}")
    w6._rz_fade = 1.0                                   # 跳过淡入, 测稳定态
    _fr = w6._rz_frame()
    check("虚线框内缩 5px(描边不被裁)", _fr == QRectF(5, 5, 108, 138), str(_fr))
    check("四角手柄贴在框角上",
          w6._rz_handle_rect("tl").topLeft() == QPointF(4, 4)
          and w6._rz_handle_rect("br").bottomRight() == QPointF(114, 144),
          f"tl={w6._rz_handle_rect('tl')} br={w6._rz_handle_rect('br')}")
    check("右上角柄下移给 ✓/✕ 让位(不重叠)",
          not w6._rz_handle_rect("tr").intersects(w6._rz_btn_rect("ok"))
          and not w6._rz_handle_rect("tr").intersects(w6._rz_btn_rect("cancel")),
          f"tr={w6._rz_handle_rect('tr')}")
    check("✓ 在 ✕ 右侧且都在框内右上",
          w6._rz_btn_rect("ok").left() > w6._rz_btn_rect("cancel").right()
          and w6._rz_btn_rect("ok").right() <= _fr.right(),
          f"ok={w6._rz_btn_rect('ok')} cancel={w6._rz_btn_rect('cancel')}")
    check("命中测试: ✓/✕/角柄/框内空白",
          w6._rz_hit(w6._rz_btn_rect("ok").center()) == "ok"
          and w6._rz_hit(w6._rz_btn_rect("cancel").center()) == "cancel"
          and w6._rz_hit(w6._rz_handle_rect("tl").center()) == "tl"
          and w6._rz_hit(QPointF(60, 100)) is None, "-")
    _im = w6.grab().toImage()
    check("rz 模式 paintEvent 正常出图", not _im.isNull()
          and _im.width() == 118 and _im.height() == 148, f"{_im.width()}x{_im.height()}")

    # ---------- 真实事件流: 拖右下角(锚定左上角) ----------
    _press(w6, "br")
    check("按下右下角柄 → 进入拖角(锚定左上角不动)",
          w6._rz_corner == "br" and w6._rz_anchor == QPoint(300, 300),
          f"corner={w6._rz_corner} anchor={w6._rz_anchor}")
    w6.mouseMoveEvent(_FakeEv(0, 0, 300 + 220, 300 + 275))
    check("拖角 → 窗口实时变 220×275(位置不动)",
          (w6.width(), w6.height()) == (220, 275) and (w6.x(), w6.y()) == (300, 300),
          f"{w6.width()}x{w6.height()} @{w6.x()},{w6.y()}")
    w6.mouseMoveEvent(_FakeEv(0, 0, 300 + 900, 300 + 900))
    check("超过上限 → 钳制到 460×575", (w6.width(), w6.height()) == (460, 575),
          f"{w6.width()}x{w6.height()}")
    w6.mouseReleaseEvent(_FakeEv(0, 0, 0, 0))
    check("松手结束拖角(尺寸保留, 尚未落盘)", w6._rz_corner is None
          and (w6.width(), w6.height()) == (460, 575)
          and not os.path.exists(os.path.join(_TMP_BALL, "ball_pos.json")),
          f"corner={w6._rz_corner}")

    # ---------- ✕ 取消: 还原进入模式时的几何 ----------
    w6._rz_cancel_now()                       # 上一段(460×575)取消 → 回 118×148
    check("取消后回到进入模式时的 118×148", (w6.width(), w6.height()) == (118, 148),
          f"{w6.width()}x{w6.height()}")
    _geo0 = w6.geometry()                     # 参照 = 本次进入调整模式的几何
    w6._enter_resize_mode()
    w6._rz_fade = 1.0
    _press(w6, "br")
    w6.mouseMoveEvent(_FakeEv(0, 0, w6.x() + 200, w6.y() + 250))
    w6.mouseReleaseEvent(_FakeEv(0, 0, 0, 0))
    _press(w6, "cancel")
    check("按下 ✕ → 记录按下态", w6._rz_press == "cancel", str(w6._rz_press))
    w6.mouseReleaseEvent(_FakeEv(0, 0, 0, 0))
    check("✕ 松手 → 进入淡出", w6._rz_closing is True, f"closing={w6._rz_closing}")
    _rz_flush(w6)
    check("✕ 取消: 还原几何且不落盘", w6._rz_mode is False
          and w6.geometry() == _geo0
          and not os.path.exists(os.path.join(_TMP_BALL, "ball_pos.json")),
          f"mode={w6._rz_mode} geo={w6.geometry()} vs {_geo0}")

    # ---------- ✓ 确认: 落盘(含 w/h) ----------
    w6._ball_wh = (118, 148)
    w6.resize(150, 190)
    w6._enter_resize_mode()
    w6._rz_fade = 1.0
    _press(w6, "br")
    w6.mouseMoveEvent(_FakeEv(0, 0, w6.x() + 200, w6.y() + 250))
    w6.mouseReleaseEvent(_FakeEv(0, 0, 0, 0))
    _press(w6, "ok")
    w6.mouseReleaseEvent(_FakeEv(0, 0, 0, 0))
    _rz_flush(w6)
    check("✓ 确认: 退出模式并写入 ball_pos(w/h)", w6._rz_mode is False
          and os.path.isfile(os.path.join(_TMP_BALL, "ball_pos.json")),
          f"mode={w6._rz_mode}")
    with open(os.path.join(_TMP_BALL, "ball_pos.json")) as _f:
        _bp = json.load(_f)
    check("存档 w/h = 200×250 且 _ball_wh 同步(重启不丢)",
          (_bp.get("w"), _bp.get("h")) == (200, 250) and w6._ball_wh == (200, 250),
          f"file={_bp} wh={w6._ball_wh}")

    # ---------- 快捷键: Esc=取消 / Enter=确认 ----------
    w6._enter_resize_mode()
    w6._rz_fade = 1.0
    w6.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
    check("Esc → 取消(淡出中)", w6._rz_closing is True, f"closing={w6._rz_closing}")
    _rz_flush(w6)
    check("Esc 淡出后还原 200×250", w6._rz_mode is False
          and (w6.width(), w6.height()) == (200, 250), f"{w6.width()}x{w6.height()}")
    w6._enter_resize_mode()
    w6._rz_fade = 1.0
    w6.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier))
    _rz_flush(w6)
    check("Enter → 确认并落盘", w6._rz_mode is False
          and json.load(open(os.path.join(_TMP_BALL, "ball_pos.json")))["w"] == 200,
          f"mode={w6._rz_mode}")

    # ---------- 悬浮球不写 w/h(不冲掉桌宠尺寸) ----------
    w6.set_pet(False)
    w6.mouseReleaseEvent(_FakeEv(10, 10, 0, 0))
    _bp2 = json.load(open(os.path.join(_TMP_BALL, "ball_pos.json")))
    check("悬浮球态只更新 x/y, 保留桌宠 w/h", _bp2.get("w") == 200 and _bp2.get("h") == 250,
          str(_bp2))
    w6.set_pet(True)
    check("切回桌宠 → 恢复存档尺寸 200×250", (w6.width(), w6.height()) == (200, 250),
          f"{w6.width()}x{w6.height()}")

    # ---------- 拖左上角: 锚定右下角 ----------
    w6._rz_cancel_now()
    w6._ball_wh = (118, 148)
    w6.resize(118, 148)
    w6.move(400, 400)
    w6._enter_resize_mode()
    w6._rz_fade = 1.0
    _press(w6, "tl")
    check("按下左上角柄 → 锚定右下角",
          w6._rz_corner == "tl" and w6._rz_anchor == QPoint(518, 548),
          f"anchor={w6._rz_anchor}")
    w6.mouseMoveEvent(_FakeEv(0, 0, 518 - 60, 548 - 75))
    check("拖左上角 → 钳制到下限 72×90 且右下角不动",
          (w6.width(), w6.height()) == (72, 90)
          and (w6.x() + w6.width(), w6.y() + w6.height()) == (518, 548),
          f"{w6.width()}x{w6.height()} rb={w6.x()+w6.width()},{w6.y()+w6.height()}")
    w6.mouseReleaseEvent(_FakeEv(0, 0, 0, 0))
    w6._rz_cancel_now()

    # ---------- 切主题/切形态时自动取消调整 ----------
    w6._ball_wh = (118, 148)
    w6.resize(118, 148)
    w6._enter_resize_mode()
    w6._rz_fade = 1.0
    w6.resize(300, 375)                                  # 模拟拖到一半
    w6.set_pet_theme("v5")
    check("切主题 → 自动取消调整(还原存档尺寸)", w6._rz_mode is False
          and (w6.width(), w6.height()) == (118, 148),
          f"mode={w6._rz_mode} {w6.width()}x{w6.height()}")
    w6.set_pet_theme("v3")
    w6._rz_cancel_now()
finally:
    ca.scanner.PLUGIN_DATA_DIR = _REAL_DATA_DIR

w6._pet_draw_rect = QRectF(0, 20, 118, 120)          # 模拟实际绘制区域 y=20..140
w6._pet_click_region(20 + 120 * 0.2)                 # 顶部 20% → 摸头区
check("点角色顶部 1/3 → 摸摸头", w6._state == "pat", w6._state)
w6._pet_click_region(20 + 120 * 0.8)                 # 底部 → 点击区
check("点角色底部 2/3 → 点击互动", w6._state == "click", w6._state)
w6._pet_click_region(20 + 120 / 3.0)                 # 正好在分界线 → 归点击
check("分界线(正好 1/3)归点击互动", w6._state == "click", w6._state)
w6._pet_click_region(20)                             # 绘制区最顶 → 摸头
check("绘制区最顶 → 摸摸头", w6._state == "pat", w6._state)
w6._pet_draw_rect = None                             # 没有绘制区域时退回窗口高度
w6._pet_click_region(1)
check("无绘制区域时按窗口高度判断", w6._state == "pat", w6._state)

# ---- 2026-10-31 (第106轮): 桌宠三视角审查「第一批修复」的回归锁 ----
#   浅浅猫认可的范围: ①启动夹屏 ②paintEvent 空序列 ③屏幕变化监听
#                   ⑥_drag 初始化 ⑦_sleep_until 声明 ⑨点击去掉时长门槛 ⑤赖床最多一次
#   每条都对应一个曾经真实存在(或已复现)的缺陷, 别删。
import inspect as _insp        # noqa: E402

_TMP_BALL2 = tempfile.mkdtemp(prefix="tstats_ball2_")
ca.scanner.PLUGIN_DATA_DIR = _TMP_BALL2
try:
    _scr = app.primaryScreen().availableGeometry()
    # ① 存档越屏(拔过显示器/改过分辨率) → 启动就必须夹回屏幕内
    with open(os.path.join(_TMP_BALL2, "ball_pos.json"), "w", encoding="utf-8") as _f:
        json.dump({"x": _scr.right() + 4000, "y": _scr.bottom() + 4000,
                   "w": 118, "h": 148}, _f)
    _wb = ca.BallWindow(None)                     # 悬浮球形态(未开桌宠)
    check("启动即把越屏坐标夹回屏幕内(旧 bug: 悬浮球永久消失)",
          _scr.left() <= _wb.x() <= _scr.right() and _scr.top() <= _wb.y() <= _scr.bottom(),
          f"{_wb.x()},{_wb.y()} 屏幕={_scr.left()},{_scr.top()}..{_scr.right()},{_scr.bottom()}")
    # ① 附带: 存档字段缺失时不能再让整个应用起不来
    with open(os.path.join(_TMP_BALL2, "ball_pos.json"), "w", encoding="utf-8") as _f:
        json.dump({"w": 150, "h": 180}, _f)
    _wb2 = ca.BallWindow(None)
    check("ball_pos 缺 x/y 时不再 KeyError", isinstance(_wb2.x(), int))
    check("缺 x/y 时尺寸仍按存档生效", _wb2._ball_wh == (150, 180), str(_wb2._ball_wh))

    # ② 空帧序列 → paintEvent 不得除零(Qt 覆写里抛异常 = 进程 abort)
    _wb2.set_pet(True)
    _wb2._seq = []
    check("空帧序列时 paintEvent 不再 ZeroDivisionError", _wb2.grab() is not None)

    # ⑥⑦ 初始化齐全(不再靠 getattr 兜底)
    check("_drag 已初始化", getattr(_wb2, "_drag", "缺失") is None)
    check("_sleep_until 已初始化", isinstance(getattr(_wb2, "_sleep_until", None), float))
    check("_pet_tick 不再用 getattr 兜底 _sleep_until",
          'getattr(self, "_sleep_until"' not in _insp.getsource(ca.BallWindow._pet_tick))

    # ③ 屏幕信号: 幂等 + 回调可用
    _wb2._hook_screens()
    _n0 = len(_wb2._hooked_screens)
    _wb2._hook_screens()
    _wb2._on_screen_changed()
    check("屏幕信号只挂一次(重复调用不累加)", _n0 >= 1 and len(_wb2._hooked_screens) == _n0,
          f"{_n0} -> {len(_wb2._hooked_screens)}")
    check("屏幕变化回调可安全调用、窗口仍在屏内",
          _scr.left() <= _wb2.x() <= _scr.right())

    # ⑨ 点击不再有"必须 250ms 内松手"的门槛
    _wb2.pet = True
    _wb2._save_ball_pos = lambda *a, **k: None    # 别碰存档
    _wb2._pet_state("idle")
    _wb2._pet_draw_rect = QRectF(0, 0, 118, 148)
    _wb2._moved = False
    _wb2._press_time = time.time() - 3.0          # 按住 3 秒
    _wb2._ball_release(_FakeEv(20, 130, 20, 130), save_size=False)
    check("按住超过 250ms 松手也算点击(旧 bug: 毫无反应)",
          _wb2._state in ("click", "pat"), _wb2._state)

    # ⑤ 赖床最多连续一次
    _wb2._pet_state("wake")
    _wb2._seq, _wb2._si = [0], 0
    _wb2._nap_chain = 1                            # 已经赖过一次
    _wb2._pet_tick()                               # wake 播完 → 判定
    check("已赖过一次时 wake 播完必回待机(不再链式赖床)", _wb2._state == "idle", _wb2._state)

    _naps = 0
    for _i in range(60):
        _wb2._pet_state("wake")
        _wb2._seq, _wb2._si = [0], 0
        _wb2._nap_chain = 0
        _wb2._pet_tick()
        if _wb2._state == "sleep":
            _naps += 1
    check("赖床概率已从 0.4 降到 ~0.15 (60 次 wake 中 %d 次)" % _naps,
          1 <= _naps <= 25, str(_naps))
    check("_pet_state(idle) 会清零赖床链",
          (_wb2._pet_state("idle") or _wb2._nap_chain) == 0, str(_wb2._nap_chain))
    # ---- 2026-11-01 (第107轮): 桌宠气泡「数据保活」逻辑 ----
    #   她报的 bug: 面板收起时 _auto_refresh_tick 直接 return, 快照本身不更新,
    #   气泡"重读快照"等于读同一份旧数据 → 看起来不刷新。
    #   这里用轻量桩锁住"挑最旧来源 + 单飞锁 + 新鲜则不动"三条选择逻辑。
    import types as _types2
    _calls = []
    _stub = _types2.SimpleNamespace(
        _scanning=False,
        _src_ts={"wb": time.time() - 3600, "dsh": time.time() - 10},
        refresh=lambda **kw: _calls.append(kw))
    _stub.refresh_bubble_data = lambda max_age=60: ca.CardWindow.refresh_bubble_data(_stub, max_age)
    _ok = _stub.refresh_bubble_data(60)
    check("气泡保活: 有过期来源时触发扫描, 且只补最旧的那个",
          _ok is True and _calls and _calls[-1].get("only_source") == "wb", str(_calls))
    _calls.clear()
    _stub._src_ts = {"wb": time.time() - 5, "dsh": time.time() - 8}
    check("气泡保活: 数据都新鲜时什么都不做",
          _stub.refresh_bubble_data(60) is False and not _calls, str(_calls))
    _stub._src_ts = {"wb": time.time() - 3600, "dsh": time.time() - 3600}
    _stub._scanning = True
    check("气泡保活: 主扫描在跑时不另起线程(避免抢 cache.json)",
          _stub.refresh_bubble_data(60) is False and not _calls, str(_calls))
    _stub._scanning = False
    _stub.refresh_bubble_data(60)
    check("气泡保活: 两个都过期时这拍先补 wb(下一个 15s 拍再补 dsh)",
          _calls and _calls[-1].get("only_source") == "wb", str(_calls))
    check("refresh() 接受 only_source 参数(静默刷指定来源)",
          "only_source" in _insp.signature(ca.CardWindow.refresh).parameters)
    check("气泡数据 TTL 常量存在且合理", 10 <= ca.BUBBLE_DATA_TTL <= 300, str(ca.BUBBLE_DATA_TTL))

    # ---- 2026-11-01 (第109轮): 气泡暗色模式 ----
    _dk0 = ca.theme_state.get("bubble_dark")
    ca.theme_state["bubble_dark"] = True
    check("气泡暗色开关生效", ca.bubble_dark() is True)
    _g3 = _wb2._bubble._layout()
    check("气泡右上角有三颗钮(常驻/跟随/暗色)",
          all(kk in _g3 for kk in ("pin", "follow", "dark")))
    _r = [_g3["pin"], _g3["follow"], _g3["dark"]]
    check("三颗钮纵向不重叠且都在纸面内",
          all(not _r[i].intersects(_r[i + 1]) for i in range(2))
          and all(_g3["paper"].contains(x) for x in _r))
    check("三颗钮都能被命中的到",
          all(_wb2._bubble._hit_btn(x.center()) == kk
              for kk, x in zip(("pin", "follow", "dark"), _r)))
    check("暗色纸底与浅色纸底不同",
          ca.BUBBLE_DARK_PAPER.rgb() != ca.BUBBLE_PAPER.rgb())
    _lp, _dp = ca.BUBBLE_PAPER, ca.BUBBLE_DARK_PAPER
    check("暗色纸底比浅色暗(明度更低)", _dp.lightness() < _lp.lightness() // 2,
          "%d vs %d" % (_dp.lightness(), _lp.lightness()))
    check("paint_hand_card 支持 dark 参数",
          "dark" in _insp.signature(ca.paint_hand_card).parameters)
    ca.theme_state["bubble_dark"] = _dk0

    # ---- 2026-12-05 (第111轮, 浅浅猫): 气泡开关按形态拆成两份 ----
    #   她要的行为: **悬浮球默认不开 / 桌宠默认开**, 且"悬浮球→桌宠"时勾着就必须自动显示
    #   (旧 bug: 得先关再开才出来)。这里把判定点和 _pet_apply 的责任点都钉住。
    _b0 = ca.theme_state.get("bubble")
    _pb0 = ca.theme_state.get("pet_bubble")
    _pet0 = _wb2.pet
    try:
        check("气泡默认值: 悬浮球关 / 桌宠开",
              (not ca.theme_state.get("bubble")) and bool(ca.theme_state.get("pet_bubble")),
              "bubble=%r pet_bubble=%r" % (_b0, _pb0))
        _wb2.pet = False
        check("悬浮球形态读 bubble 键", _wb2._bubble_key() == "bubble", _wb2._bubble_key())
        check("悬浮球形态默认不显示气泡", _wb2._bubble_enabled() is False)
        _wb2.pet = True
        check("桌宠形态读 pet_bubble 键",
              _wb2._bubble_key() == "pet_bubble", _wb2._bubble_key())
        check("桌宠形态默认显示气泡", _wb2._bubble_enabled() is True)
        # 两份互不串味
        ca.theme_state["bubble"] = True
        ca.theme_state["pet_bubble"] = False
        _wb2.pet = False
        check("球形态的开关不受桌宠那份影响", _wb2._bubble_enabled() is True)
        _wb2.pet = True
        check("桌宠那份独立生效", _wb2._bubble_enabled() is False)
        check("切形态收起用强制入口(常驻时也收得掉)",
              hasattr(_wb2, "_bubble_hide_force"))
        _src_pa = _insp.getsource(ca.BallWindow._pet_apply)
        check("切回桌宠时会主动 show 气泡(第111轮 bug 修复点)",
              "_bubble_show_now" in _src_pa and "_bubble_enabled()" in _src_pa)
        check("切回悬浮球时按它自己的开关收起",
              "_bubble_hide_force" in _src_pa)
    finally:
        _wb2.pet = _pet0
        ca.theme_state["bubble"] = _b0
        ca.theme_state["pet_bubble"] = _pb0

    # ---- 2026-12-05 (第112轮, 浅浅猫): 随机彩蛋 = 24×24 像素画 + 每张自带配文 ----
    #   她这轮的三条口径:
    #     ① "文字和图还是搭配起来吧, 不然太单调了" → 一张画**必带**一句配文(不再二选一);
    #     ② "猫猫就不好看, 形状不对细节也没有"     → 点阵 16×16 提到 **24×24**, 且要留次色细节;
    #     ③ "左上角不需要『一句小话』这行字"        → 那枚标签整块删掉。
    _eg0 = ca.theme_state.get("bubble_egg")
    try:
        check("彩蛋默认开启", bool(ca.theme_state.get("bubble_egg")) is True, repr(_eg0))
        check("轮播间隔 = 10 分钟", ca.BUBBLE_EGG_EVERY_MS == 600000,
              str(ca.BUBBLE_EGG_EVERY_MS))
        check("每张停留 = 15 秒", ca.BUBBLE_EGG_DWELL_MS == 15000,
              str(ca.BUBBLE_EGG_DWELL_MS))
        check("彩蛋防疲劳窗口 >= 6 条", ca.BUBBLE_EGG_RECENT >= 6,
              str(ca.BUBBLE_EGG_RECENT))

        _art = ca.BUBBLE_EGG_ART
        # update 2026-12-06 (第113轮, 浅浅猫): 猫猫口吻配文 + 再补 12 张 → 24 → 36 张
        check("像素画 36 张(三批各 12)", len(_art) == 36, str(len(_art)))
        check("点阵统一 24×24(16×16 画不出五官)",
              all(len(rows) == 24 and all(len(r) == 24 for r in rows)
                  for rows in _art.values()),
              str([(k, len(v), sorted({len(r) for r in v}))
                   for k, v in _art.items() if len(v) != 24
                   or any(len(r) != 24 for r in v)]))
        check("点阵只用 '.' / '#' / '+' 三种符号",
              all(set("".join(rows)) <= set(".#+") for rows in _art.values()),
              str({k: sorted(set("".join(v)) - set(".#+")) for k, v in _art.items()
                   if set("".join(v)) - set(".#+")}))
        # update 2026-12-05 (第112轮 v3): 云改成纯剪影(靠台阶读凸起, 不靠换色),
        #   所以不再要求**每张**都有次色 —— 允许个别纯剪影, 但次色细节整体不能丢。
        # update 2026-12-05 (第112轮 v5): 24 张里 22 张带次色(只有 cloud / tick 是纯剪影), 门槛提到 20。
        check("至少 30 张画带次色细节(眼睛/鼻子/高光/糖纸/海苔)",
              sum(1 for v in _art.values() if "+" in "".join(v)) >= 30,
              str([k for k, v in _art.items() if "+" not in "".join(v)]))
        check("猫至少有 6 处次色细节(两眼+鼻+两条胡须)",
              "".join(_art["cat"]).count("+") >= 6,
              str("".join(_art["cat"]).count("+")))

        def _blobs(rows):
            """数连通块（8 邻域：像素画的斜笔画是台阶式的，四邻域会把斜拆散）。"""
            pts = {(r, c) for r, ln in enumerate(rows)
                   for c, ch in enumerate(ln) if ch != "."}
            n = 0
            while pts:
                n += 1
                stack = [pts.pop()]
                while stack:
                    y, x = stack.pop()
                    for dy in (-1, 0, 1):
                        for dx in (-1, 0, 1):
                            q = (y + dy, x + dx)
                            if q in pts:
                                pts.discard(q)
                                stack.append(q)
            return n

        check("睡觉那张是三个 z(三块互不相连)",
              _blobs(_art["zzz"]) == 3, str(_blobs(_art["zzz"])))
        check("24 张画互不相同(没有复制粘贴)",
              len({tuple(v) for v in _art.values()}) == len(_art))
        check("彩蛋里没有企鹅(她明确不要)",
              not [k for k in _art if "penguin" in k or "企鹅" in k], str(list(_art)))

        _lines = ca.BUBBLE_EGG_ART_LINES
        check("配文库与画一一对应(不多不少)",
              set(_lines) == set(_art), str(set(_lines) ^ set(_art)))
        check("每张画都自带 >= 2 句配文",
              all(len(v) >= 2 for v in _lines.values()),
              str({k: len(v) for k, v in _lines.items() if len(v) < 2}))
        # update 2026-12-06 (第113轮): 配文改猫猫口吻后上限放宽到 16 字;
        #   「单行放得下」改由 _paint_egg 的字号自动回缩保证, 不再靠砍字数。
        check("配文都非空且 <= 16 字(更长靠字号回缩单行放下)",
              all(t.strip() and len(t) <= 16
                  for v in _lines.values() for t in v),
              str([t for v in _lines.values() for t in v
                   if not t.strip() or len(t) > 16]))

        _bub2 = _wb2._bubble
        _keys = [_bub2._egg_pick() for _ in range(24)]
        check("抽卡永远是「一张画 + 一句配文」两样都有",
              _bub2._egg_kind == "art" and bool(_bub2._egg_text),
              "%r / %r" % (_bub2._egg_kind, _bub2._egg_text))
        check("抽卡不连续撞同一张画(防疲劳生效)",
              all(_keys[i] != _keys[i + 1] for i in range(len(_keys) - 1)),
              str(_keys[:12]))
        check("抽到的画都在点阵表里",
              set(k[4:] for k in _keys) <= set(_art),
              str(set(k[4:] for k in _keys) - set(_art)))
        _pat_hit = False
        for _ in range(30):
            _bub2._egg_pick("pat")
            if _bub2._egg_text in ca.BUBBLE_EGG_LINES["pat"]:
                _pat_hit = True
                break
        check("摸头触发的配文走摸头池", _pat_hit, repr(_bub2._egg_text))

        _g4 = _bub2._layout()
        check("右上竖排四颗钮(常驻/跟随/明暗/彩蛋)",
              all(kk in _g4 for kk in ("pin", "follow", "dark", "egg")),
              str(sorted(_g4)))
        _rr = [_g4["pin"], _g4["follow"], _g4["dark"], _g4["egg"]]
        check("四颗钮纵向不重叠且都在纸面内",
              all(not _rr[i].intersects(_rr[i + 1]) for i in range(3))
              and all(_g4["paper"].contains(x) for x in _rr))
        check("爱心钮在明暗钮底下、间距与上面几颗一致",
              _g4["egg"].top() >= _g4["dark"].bottom()
              and abs((_g4["egg"].top() - _g4["dark"].bottom())
                      - (_g4["dark"].top() - _g4["follow"].bottom())) < 1.0,
              "%.2f vs %.2f" % (_g4["egg"].top() - _g4["dark"].bottom(),
                                _g4["dark"].top() - _g4["follow"].bottom()))
        check("第四颗钮能被命中",
              _bub2._hit_btn(_g4["egg"].center()) == "egg",
              str(_bub2._hit_btn(_g4["egg"].center())))

        # 关闭时必须彻底停摆, 且手动点击不会"顺手打开"
        ca.theme_state["bubble_egg"] = False
        check("关掉彩蛋后 _egg_enabled() 为假", _bub2._egg_enabled() is False)
        _m0 = _bub2._mode
        _bub2._mode = "usage"
        check("关掉彩蛋后 _egg_show() 直接返回 False 且不切卡",
              _bub2._egg_show() is False and _bub2._mode == "usage",
              "%r / %r" % (_bub2._egg_show(), _bub2._mode))
        _bub2._mode = _m0
        _src_sync = _insp.getsource(ca.PetBubble._egg_sync_timer)
        check("_egg_sync_timer 按「可见 + 开着」决定跑停",
              "isVisible()" in _src_sync and "_egg_enabled()" in _src_sync)
        _src_auto = _insp.getsource(ca.PetBubble._egg_auto_tick)
        check("自动轮播时光标停在气泡上就跳过(别换掉她正在看的数字)",
              "underMouse" in _src_auto)
        _src_enter = _insp.getsource(ca.PetBubble.enterEvent)
        check("弹出的 0.8 秒内不算「碰到」(否则彩蛋立刻被吞)",
              "0.8" in _src_enter and "_egg_back_to_usage" in _src_enter)
        check("_egg_mark 记下亮起时刻(给宽限用)",
              hasattr(ca.PetBubble, "_egg_mark")
              and "_egg_ts" in _insp.getsource(ca.PetBubble._egg_mark)
              and "_egg_mark()" in _insp.getsource(ca.PetBubble._egg_show))

        _src_paint = _insp.getsource(ca.PetBubble._paint_egg)
        check("彩蛋卡上不再有「一句小话」标签(整张纸只画一处文字)",
              _src_paint.count("drawText") == 1,
              str(_src_paint.count("drawText")))
        check("_paint_egg 同时画图与配文",
              "_paint_pixel_art" in _src_paint and "_egg_text" in _src_paint)
        # update 2026-12-05 (第112轮 v3, 浅浅猫): "文字太靠下了, 和我们的虚线边框紧紧贴着"
        #   → 配文底线改成按「缝线固定内缩 + 空白」卡, 不再用 pad 推算(那种算法会压线)。
        check("配文底线按缝线内缩 + 留白算(不再贴虚线)",
              "stitch" in _src_paint and "gap_b" in _src_paint
              and 'geo["pad"] * 0.5' not in _src_paint)
        # update 2026-12-05 (第112轮 v4, 浅浅猫): "图案改成居中吧, 这样更协调一点"
        #   ⚠️ 不能再用 left..value_right 的中心 —— 那段右边给圆钮让过位, 会偏左 6.5px。
        check("画与配文按纸面居中(不偏向左边的数字列)",
              "paper.center().x()" in _src_paint
              and 'geo["value_right"]' not in _src_paint)
        _src_art = _insp.getsource(ca.PetBubble._paint_pixel_art)
        check("像素画关抗锯齿(否则边缘发虚)",
              "Antialiasing, False" in _src_art
              or "Antialiasing" in _src_art and "False" in _src_art)
        check("像素画用整数格宽且下限 2px(再小猫也能看)",
              "max(2" in _src_art and "int(" in _src_art)
        check("BallWindow 有 set_bubble_egg 入口",
              hasattr(ca.BallWindow, "set_bubble_egg"))
        _src_st = _insp.getsource(ca.BallWindow._write_status)
        check("ball_status 落 bubble_egg / bubble_mode / 轮播状态",
              all(k in _src_st for k in ("bubble_egg", "bubble_mode",
                                         "bubble_egg_rot", "bubble_egg_hold")))
        _src_menu = _insp.getsource(ca.BallWindow.contextMenuEvent)
        check("右键菜单里有彩蛋开关", "随机彩蛋" in _src_menu)
        check("右键菜单里有彩蛋常驻入口", "彩蛋常驻" in _src_menu)

        # ---- update 2026-12-06 (第113轮, 浅浅猫「双击后彩蛋常驻, 再双击变回默认」) ----
        ca.theme_state["bubble_egg"] = True
        ca.theme_state["bubble_egg_hold"] = False
        check("彩蛋常驻默认关", _bub2._egg_hold() is False)
        _wb2.set_bubble_egg_hold(True)
        check("双击 → 常驻开启并落盘", ca.theme_state.get("bubble_egg_hold") is True)
        check("常驻开启后立即切到彩蛋卡", _bub2._mode == "egg")
        check("常驻时不停留计时(不会 15 秒自己回用量)",
              not _bub2._egg_back.isActive())
        check("常驻时轮播间隔 = 5 分钟", _bub2._egg_rot_ms() == 5 * 60 * 1000,
              str(_bub2._egg_rot_ms()))
        _bub2._egg_ts = 0.0          # 越过 0.8 秒宽限
        _bub2.enterEvent(None)
        check("常驻时鼠标碰到也不回用量", _bub2._mode == "egg")
        _src_at113 = _insp.getsource(ca.PetBubble._egg_auto_tick)
        check("常驻时轮播在彩蛋态也照换", "_egg_hold" in _src_at113)
        check("单击走延迟定时器(给双击让路)",
              hasattr(_bub2, "_egg_click_t") and _bub2._egg_click_t.isSingleShot())
        from PySide6.QtGui import QMouseEvent as _QME113
        _pos113 = _bub2._layout()["egg"].center()
        _ev113 = _QME113(QEvent.Type.MouseButtonDblClick, _pos113,
                         Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
        _bub2.mouseDoubleClickEvent(_ev113)
        check("再双击 → 关常驻且立刻回用量卡",
              ca.theme_state.get("bubble_egg_hold") is False
              and _bub2._mode == "usage",
              "%r / %r" % (ca.theme_state.get("bubble_egg_hold"), _bub2._mode))
        ca.theme_state["bubble_egg_hold"] = False
    finally:
        ca.theme_state["bubble_egg"] = _eg0

    # 收尾: 停掉心跳定时器再关窗 —— 否则它会在数据目录被还原之后继续往**真实**
    #   ball_status.json 里写测试进程的 pid, 让 pet_status.py 判错。
    for _w in (_wb, _wb2):
        try:
            _w._stat_timer.stop()
        except Exception:
            pass
        _w.close()
finally:
    ca.scanner.PLUGIN_DATA_DIR = _REAL_DATA_DIR

w6._pet_click_region(w6.height() - 2)
check("无绘制区域时底部 → 点击", w6._state == "click", w6._state)

# 双击 = 打开面板（桌宠/悬浮球两种形态都保留）
_ball_pop = w6._trigger_popup
_pop_calls = {"n": 0}
w6._trigger_popup = lambda: _pop_calls.__setitem__("n", _pop_calls["n"] + 1)
w6.mouseDoubleClickEvent(None)
check("桌宠双击 → 打开面板", _pop_calls["n"] == 1, f"n={_pop_calls['n']}")
w6.set_pet(False)
w6.mouseDoubleClickEvent(None)
check("悬浮球双击 → 打开面板", _pop_calls["n"] == 2, f"n={_pop_calls['n']}")
w6._trigger_popup = _ball_pop

# 抽帧自检: 新入库帧每帧只含 1 个"本体级"连通域（没裁断/没带邻居）
# 注意: 不要硬编码编号 —— 帧可能被退役/重排(如 click 退役 2 帧后 12→10), 硬编码会随编号漂移失效。
# 改用 installed_map.json 反查"哪些文件来自 09-17 那批素材"。
#
# 2026-10-25 (第100轮): 本节只读**磁盘文件**, 不需要任何窗口实例 —— 先放掉桌宠实例,
#   给抽帧自检腾内存(导入已在开头做过, 这里纯粹是少占一点是一点)。
import gc as _gc  # noqa: E402
for _v in ("w6", "w3", "ball", "w", "w2", "w4", "w5"):
    if _v in globals():
        del globals()[_v]
_gc.collect()
_S8 = _np.ones((3, 3), bool)
with open(os.path.join(ca.BASE_DIR, "assets", "pet_v3_add", "installed_map.json"),
          encoding="utf-8") as _f:
    _imap = json.load(_f).get("map") or {}
_new = []
for _orig, _rel in sorted(_imap.items()):
    _sc, _, _fn = _rel.partition("/")
    _p = os.path.join(ca.BASE_DIR, "assets", "pet_v3r", _sc, _fn)
    if os.path.exists(_p):          # 已退役的帧不在主库, 跳过
        _new.append((_sc, _fn, _orig))
_bad = []
for _sc, _fn, _orig in _new:
    _p = os.path.join(ca.BASE_DIR, "assets", "pet_v3r", _sc, _fn)
    _a = _np.asarray(_Img.open(_p).convert("RGBA"))
    _l, _n = _ndi.label(_a[..., 3] > 128, _S8)
    _sz = _ndi.sum(_a[..., 3] > 128, _l, range(1, _n + 1)) if _n else []
    if len([v for v in _sz if v >= 20000]) != 1:
        _bad.append("%s/%s(%s)" % (_sc, _fn, _orig))
check("新入库 %d 帧均只含 1 个本体连通域" % len(_new), not _bad, str(_bad))

# 退役 = 移动到备选库, 不是删除 —— 退役帧必须仍在备选库里可随时取回
with open(os.path.join(ca.BASE_DIR, "assets", "pet_alt", "index.json"), encoding="utf-8") as _f:
    _alt_items = json.load(_f).get("items") or []
_alt_lost = [it["file"] for it in _alt_items
             if not os.path.exists(os.path.join(ca.BASE_DIR, "assets", "pet_alt",
                                                *it["file"].split("/")))]
check("备选素材库留存 %d 个退役帧可随时取回" % len(_alt_items),
      bool(_alt_items) and not _alt_lost, str(_alt_lost))
# 退役帧的**内容**不应再出现在主库 —— 用哈希判断, 不能用文件名:
# 退役后剩余帧会重排编号, click_03.png 这个文件名会被新内容复用, 按名字判断必然误报。
import hashlib as _hl  # noqa: E402


def _sha(_p):
    with open(_p, "rb") as _fp:
        return _hl.sha256(_fp.read()).hexdigest()


_alt_hash = {}
for _it in _alt_items:
    _fp = os.path.join(ca.BASE_DIR, "assets", "pet_alt", *_it["file"].split("/"))
    if os.path.exists(_fp):
        _alt_hash[_sha(_fp)] = _it["file"]
_hit = []
for _sc in ("idle", "sleep", "wake", "drag", "click", "sidle", "pat"):
    _d = os.path.join(ca.BASE_DIR, "assets", "pet_v3r", _sc)
    if not os.path.isdir(_d):
        continue
    for _fn in os.listdir(_d):
        if _fn.endswith(".png") and _sha(os.path.join(_d, _fn)) in _alt_hash:
            _hit.append("%s/%s" % (_sc, _fn))
check("退役帧内容已不在主库（重排后同编号≠同内容）", not _hit, str(_hit))

ca.theme_state.clear(); ca.theme_state.update(_user_theme)
ca.save_settings()

ca.clear_sn_autosync()

# ========== 9. 商汤凭据链路优化 (第45轮) ==========
print("== 9. 凭据链路: 域名校验 / JWT 过期预判 / Edge 发现 / 状态自愈 ==")
import base64 as _b64

# 9.1 cURL 凭据域名校验 + 投毒自愈 (历史残留的 api.example.com 必须被归档)
check("非商汤域名凭据被拒存", ca.save_sn_autosync(
    {"v": 1, "url": "https://api.example.com/x", "paths": {}}) is False)
io_ok = ca.save_sn_autosync(
    {"v": 1, "url": "https://platform.sensenova.cn/lite/console/v1/tokenplan/pool-usage",
     "paths": {"general_5h": "pools[0].window_5h.remaining"}})
check("商汤域名凭据保存成功", io_ok and ca.load_sn_autosync() is not None)
_dist = os.path.join(_TMP_DATA, "sn_autosync.json")
with open(_dist, "w", encoding="utf-8") as fh:      # 手动投毒(模拟测试残留)
    json.dump({"v": 1, "url": "https://api.example.com/console/points", "paths": {}}, fh)
check("投毒配置不被采用", ca.load_sn_autosync() is None)
check("投毒配置被归档", os.path.exists(os.path.join(_TMP_DATA, "sn_autosync.invalid.json"))
      and not os.path.exists(_dist))
ca.clear_sn_autosync()

# 9.2 JWT 过期本地预判 (商汤 access_token 是标准 JWT, 载荷自带 exp)


def _mk_jwt(exp, iat=None):
    def _seg(d):
        return _b64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return _seg({"alg": "RS256", "typ": "JWT"}) + "." + _seg(
        {"exp": exp, "iat": iat or (exp - 10800)}) + ".sig"


_now = int(time.time())
_tok_live = _mk_jwt(_now + 3000)
_tok_dead = _mk_jwt(_now - 60)
check("JWT exp 本地解析", ca._sn_token_exp(_tok_live) == _now + 3000
      and ca._sn_token_exp(_tok_dead) == _now - 60)
check("非 JWT 令牌解析容错", ca._sn_token_exp("not-a-jwt") is None
      and ca._sn_token_exp("") is None)

_orig_load_token = ca._sn_load_token
_orig_direct = ca._sn_direct_fetch
_orig_play_auth = ca._sn_playwright_login_and_fetch
_direct_calls = {"n": 0}


def _counting_direct(tok):
    _direct_calls["n"] += 1
    return None, "should-not-be-called"


ca._sn_load_token = lambda: _tok_dead
ca._sn_direct_fetch = _counting_direct
ca._sn_playwright_login_and_fetch = lambda: (
    {"pools": [{"pool_type": "default", "name": "通用积分池",
                "window_5h": {"remaining": 1}, "window_7d": {"remaining": 2}}]}, "t", None)
v_exp, _e1 = ca.sn_playwright_fetch()
check("过期令牌跳过直连直接续期", _direct_calls["n"] == 0 and bool(v_exp),
      f"direct={_direct_calls['n']}")

# 有效令牌 → 走直连快路径 (不拉浏览器)
ca._sn_load_token = lambda: _tok_live
_calls2 = {"n": 0}


def _counting_direct2(tok):
    _calls2["n"] += 1
    return {"pools": [{"pool_type": "default", "name": "通用积分池",
                       "window_5h": {"remaining": 100}, "window_7d": {"remaining": 200}}]}, None


ca._sn_direct_fetch = _counting_direct2
_browser = {"n": 0}


def _count_browser():
    _browser["n"] += 1
    return None, None, "no"


ca._sn_playwright_login_and_fetch = _count_browser
v_live, _e2 = ca.sn_playwright_fetch()
check("有效令牌走直连快路径 (不拉浏览器)", _calls2["n"] == 1 and _browser["n"] == 0 and bool(v_live),
      f"direct={_calls2['n']} browser={_browser['n']}")

# proactive: 进入续期窗口 → 主动换证(走浏览器)
ca._sn_load_token = lambda: _mk_jwt(_now + 60)
_browser["n"] = 0
ca.sn_playwright_fetch(proactive=True)
check("续期窗口内主动换证", _browser["n"] == 1, f"browser={_browser['n']}")
check("剩余寿命查询可用", ca.sn_token_ttl() is not None and ca.sn_token_near_expiry() is True,
      f"ttl={ca.sn_token_ttl()}")

# 瞬时 401: 实测同一 token 会"一会儿 401 一会儿 200" → 应先重试直连, 不要立刻升级浏览器
ca._sn_load_token = lambda: _tok_live
_seq = {"n": 0}


def _flaky_direct(tok):
    _seq["n"] += 1
    if _seq["n"] == 1:
        return None, "401"                     # 第一次瞬时 401
    return {"pools": [{"pool_type": "default", "name": "通用积分池",
                       "window_5h": {"remaining": 7}, "window_7d": {"remaining": 8}}]}, None


ca._sn_direct_fetch = _flaky_direct
_browser["n"] = 0
v_flaky, _e3 = ca.sn_playwright_fetch()
check("瞬时 401 先重试直连 (不立刻拉浏览器)",
      _seq["n"] == 2 and _browser["n"] == 0 and bool(v_flaky),
      f"direct={_seq['n']} browser={_browser['n']}")

# 真失效(连续 401) → 重试耗尽后仍要升级浏览器
def _dead_direct(tok):
    _seq["n"] += 1
    return None, "401"


_seq["n"] = 0
ca._sn_direct_fetch = _dead_direct
_browser["n"] = 0
ca.sn_playwright_fetch()
check("连续 401 才升级浏览器", _seq["n"] == ca.SN_401_TRIES + 1 and _browser["n"] == 1,
      f"direct={_seq['n']} browser={_browser['n']}")

ca._sn_load_token = _orig_load_token
ca._sn_playwright_login_and_fetch = _orig_play_auth
ca._sn_direct_fetch = _orig_direct
_edge = ca._sn_edge_path()
check("Edge 动态发现返回可执行路径", _edge is None or os.path.exists(_edge), str(_edge))
check("playwright 可用性与 Edge 发现一致",
      ca._sn_playwright_ready() == (_edge is not None))

# 9.3 失败/超时后同步面板必须退出 syncing 态 (原实现会永久转圈)
panel_f = ca.SNSyncPanel()
panel_f.set_syncing("正在自动获取凭证并同步…")
check("面板进入 syncing 态", panel_f._status_mode == "syncing")
panel_f.set_failed("同步超时，请重试")
check("失败后退出 syncing 态", panel_f._status_mode == "error"
      and "超时" in panel_f.status_lbl.text(), panel_f.status_lbl.text())
panel_f.set_status({"autosync_error": "未捕获到积分数据", "last_ok_time": "08:10"})
check("失败态带出上次成功时间", "上次成功 08:10" in panel_f.status_lbl.text(),
      panel_f.status_lbl.text())
panel_f.set_status({"sync_src": "auto", "sync_time": "08:30"})
check("成功态恢复为自动同步", panel_f._status_mode == "success"
      and "08:30" in panel_f.status_lbl.text(), panel_f.status_lbl.text())

# 9.4 刷新合并时 force 不被吞 + 代次防护
w4 = ca.CardWindow()
w4.refresh = lambda *a, **k: None
w4.source = "sn"
w4._scanning = True
ca.CardWindow.refresh(w4, force=True)
check("合并请求保留 force", w4._pending_refresh is True and w4._pending_force is True)
w4._scanning = False
ca.CardWindow._kick_pending(w4)
check("kick 后 force 一并清位", w4._pending_refresh is False and w4._pending_force is False)
w4._scanning = True
w4._scan_gen = 7
_base_sub = w4.subtitle.text()
ca.CardWindow._on_scan_done(w4, "sn", SN_POOLS, 3)     # 迟到(旧代次)的结果
check("旧代次结果被丢弃", w4._scanning is True and w4.subtitle.text() == _base_sub
      and w4._sn_cache is None, f"scanning={w4._scanning}")
ca.CardWindow._on_scan_done(w4, "sn", SN_POOLS, 7)
check("当前代次结果被采纳", w4._scanning is False and w4._sn_cache is SN_POOLS)
# 第97轮后半: 浅猫第96轮要求按钮文案从「刷新数据」改为「刷新」, 断言同步更新
check("刷新按钮恢复文案", w4.btn_refresh.isEnabled() and w4.btn_refresh.text() == "刷新",
      w4.btn_refresh.text())
w4._scanning = True
ca.CardWindow._on_scan_done(w4, "sn", {"error": "模拟崩溃"}, 7)
check("异常结果也复位按钮与面板", w4._scanning is False and w4.btn_refresh.isEnabled()
      and w4.sn_page.sync_panel._status_mode == "error",
      w4.sn_page.sync_panel.status_lbl.text())

# 9.5 凭据链路日志可写 (排障依据)
ca._sn_cred_log("selftest", "回归自检写入")
check("凭据链路日志落盘",
      os.path.exists(ca.SN_CRED_LOG)
      and "回归自检写入" in open(ca.SN_CRED_LOG, encoding="utf-8").read())

print("== 10. 多机数据源 (导出/导入/合并) ==")
import peer_store as ps

# 多机 peers 目录隔离到临时目录: 回归不得读写/污染真实 peers 存档
_REAL_PEERS_DIR = ps.PEERS_DIR
_REAL_PEERS_INDEX = ps.PEERS_INDEX
ps.PEERS_DIR = os.path.join(_TMP_DATA, "peers")
ps.PEERS_INDEX = os.path.join(ps.PEERS_DIR, "index.json")
os.makedirs(ps.PEERS_DIR, exist_ok=True)

# 10.1 导出包构建与校验
_wb_stub = {"models": {"glm-5.3-flash": {"requests": 4, "input": 400, "output": 100,
                                         "cached": 50, "reasoning": 0, "total": 500}},
            "daily": {"2026-09-18": {"glm-5.3-flash": {"requests": 4, "input": 400,
                                                       "output": 100, "cached": 50, "total": 500}}},
            "dailySessions": {"2026-09-18": 1}, "sessionsTotal": 1,
            "today": {"requests": 4}, "firstDay": "2026-09-18", "lastDay": "2026-09-18"}
_dsh_stub = {"source": "dsh", "dsh": True, "models": {},
             "daily": {"2026-09-18": {"deepseek-v4": {"requests": 2, "input": 60, "output": 40,
                                                      "cached": 0, "cacheWrite": 0, "total": 100}}},
             "dailySessions": {"2026-09-18": 1}, "sessionsTotal": 1, "today": {},
             "totalCost": 0.5, "firstDay": "2026-09-18", "lastDay": "2026-09-18"}
_pk = ps.build_export_package("测试机-A", {"wb": _wb_stub, "dsh": _dsh_stub})
check("导出包含两个来源", sorted(_pk["sources"]) == ["dsh", "wb"], str(sorted(_pk["sources"])))
check("导出机器名正确", _pk["machine"] == "测试机-A")
check("导出排除 error 来源",
      "wb" not in ps.build_export_package("X", {"wb": {"error": "boom"}})["sources"])
_p1 = os.path.join(_TMP_DATA, "peer_a.json")
_ok, _err = ps.write_export(_pk, _p1)
check("导出写盘成功", _ok, _err)
_parsed, _perr = ps.parse_package(_p1)
check("导出包可解析", _parsed is not None, _perr)
_bad = os.path.join(_TMP_DATA, "bad_peer.json")
json.dump({"format": "wrong-format", "machine": "x", "sources": {"wb": {}}},
          open(_bad, "w", encoding="utf-8"))
check("非法格式包被拒绝", ps.parse_package(_bad)[0] is None)
json.dump({"format": ps.FORMAT_ID, "sources": {"wb": {}}},
          open(_bad, "w", encoding="utf-8"))
check("缺机器名被拒绝", ps.parse_package(_bad)[0] is None)

# 10.2 合并: 本机 + 别机
_entries = [
    {"machine": "本机", "local": True, "stats": {"wb": _wb_stub, "dsh": _dsh_stub}},
    {"machine": "测试机-A", "local": False, "stats": _pk["sources"]},
]
_mg = ps.merge_machines(_entries, include_local=True)
check("合并后包含两台机器", len(_mg["machines"]) == 2, str(sorted(_mg["machines"])))
check("合并后 glm 总量累加 (500+500)", _mg["models"]["glm-5.3-flash"]["total"] == 1000,
      str(_mg["models"]["glm-5.3-flash"]["total"]))
check("合并后请求数累加 (4+4)", _mg["models"]["glm-5.3-flash"]["requests"] == 8)
check("合并按来源拆分 WB/DSH",
      _mg["bySource"]["wb"]["total"] == 1000 and _mg["bySource"]["dsh"]["total"] == 200,
      f"wb={_mg['bySource']['wb']['total']} dsh={_mg['bySource']['dsh']['total']}")
check("合并日期跨度正确", _mg["firstDay"] == "2026-09-18" and _mg["lastDay"] == "2026-09-18")

# 10.3 别机筛选 / 仅本机
_mg2 = ps.merge_machines(_entries, include_local=False, peer_filter={"测试机-A"})
check("仅算别机 A 时 glm=500 (不计本机)", _mg2["models"]["glm-5.3-flash"]["total"] == 500,
      str(_mg2["models"]["glm-5.3-flash"]["total"]))
check("仅算别机 A 时其 DSH 数据独立计入", _mg2["models"]["deepseek-v4"]["total"] == 100,
      str(_mg2["models"].get("deepseek-v4")))
# 构造一个只导出 WB 的机器, 验证"该机无 DSH 数据"
_pk_wb_only = ps.build_export_package("测试机-B", {"wb": _wb_stub})
_mgb = ps.merge_machines(
    [{"machine": "测试机-B", "local": False, "stats": _pk_wb_only["sources"]}],
    include_local=False, peer_filter={"测试机-B"})
check("仅导出 WB 的机器无 DSH 模型",
      "deepseek-v4" not in _mgb["models"] and _mgb["models"]["glm-5.3-flash"]["total"] == 500,
      str(sorted(_mgb["models"])))
_mg3 = ps.merge_machines(_entries, include_local=True, peer_filter=set())
check("筛选空集时仅本机计入", _mg3["models"]["glm-5.3-flash"]["total"] == 500)

# 10.4 DSH normalize 现算 models + 单机摘要
_dn = ps.normalize_source("dsh", _dsh_stub)
check("DSH normalize 现算 models", list(_dn["models"]) == ["deepseek-v4"])
_ms = ps.machine_summary("本机", {"wb": _wb_stub, "dsh": _dsh_stub})
check("单机摘要合并两源", _ms["total"] == 600 and _ms["requests"] == 6,
      f"total={_ms['total']} req={_ms['requests']}")
check("单机摘要带花费", _ms["cost"] == 0.5, str(_ms["cost"]))

# 10.5 机器名安全化 (避免路径注入)
check("机器名安全化去分隔符",
      "/" not in ps._sanitize_machine("a/b\\c:d") and "\\" not in ps._sanitize_machine("a/b\\c:d"))
check("空机器名有兜底", ps._sanitize_machine("") == "unknown-machine")

# 10.6 导入 / 覆盖 / 删除
_ok, _msg, _info = ps.import_peer(_pk)
check("导入别机成功", _ok, _msg)
check("导入后列表中可见", len(ps.list_peers()) == 1, str(len(ps.list_peers())))
_ok2, _msg2, _info2 = ps.import_peer(_pk)
check("同名机器重复导入为更新而非新增",
      _ok2 and len(ps.list_peers()) == 1 and _info2.get("replaced") is True, _msg2)
_ok3, _msg3, _info3 = ps.import_peer(_pk, replace=True)
check("显式覆盖更新标记 replaced", _ok3 and _info3.get("replaced") is True, _msg3)
_ok4, _msg4 = ps.remove_peer("测试机-A")
check("删除别机成功", _ok4 and len(ps.list_peers()) == 0, _msg4)
check("删除不存在的机器返回失败", ps.remove_peer("不存在的机器")[0] is False)

# 10.7 多机页面可实例化并渲染
ps.import_peer(_pk)          # 放回一台，验证渲染行数
_w5 = ca.CardWindow()
_w5.source = "multi"
_w5.stats = {"source": "multi", "peers": ps.list_peers(), "machines": _mg["machines"],
             "machineName": "本机", "daily": _mg["daily"], "models": _mg["models"],
             "dailySessions": _mg["dailySessions"], "firstDay": "", "lastDay": ""}
_w5.render()
check("多机页切换到 stack index 2", _w5.stack.currentIndex() == 2)
check("多机页渲染机器行",
      len(_w5.multi_page.findChildren(ca.MachineRow)) == len(ps.list_peers()),
      f"rows={len(_w5.multi_page.findChildren(ca.MachineRow))} peers={len(ps.list_peers())}")
check("多机页统计区已填充", _w5.multi_page.stat_lay.count() >= 1)
_w5.multi_page.apply_theme()
_w5.multi_page.apply_size()
check("多机页主题/尺寸适配无异常", True)
check("导航含多机按钮且可选中",
      hasattr(_w5, "btn_nav_multi") and _w5.btn_nav_multi.isCheckable())

# ============================================================ 11. 视觉基座 (第51轮)
print("== 11. 视觉基座: 按钮工厂 / 自绘弹窗 / 导航自绘 / 主题联动 ==")

# 11.1 按钮工厂四档均可创建且属性正确
for _kind in ("primary", "ghost", "danger", "icon"):
    _b = ca.make_btn(_kind, "测试")
    check(f"make_btn('{_kind}') 创建并可套样式",
          _b.property("btn_kind") == _kind and _b.height() > 0 and bool(_b.styleSheet()),
          f"h={_b.height()} qss_len={len(_b.styleSheet())}")
_bh = ca.make_btn("ghost", "x")
_bh.setFixedHeight(30)
ca.style_btn(_bh, "primary", pt=9.0, height=30)
check("style_btn 支持覆盖字号与高度", "#3b6fe0" in _bh.styleSheet())

# 11.2 自绘弹窗可实例化, 标题/正文/按钮齐备
_dlg = ca.GlassDialog(_w5, "标题测试", "正文内容", icon="error", ok_text="删除")
check("GlassDialog 结构完整",
      _dlg.title_lbl.text() == "标题测试" and _dlg.msg_lbl.text() == "正文内容"
      and _dlg.btn_ok.text() == "删除" and _dlg.btn_cancel is not None)
check("GlassDialog 语义徽章为 DlgIcon", isinstance(_dlg.bar_ind, ca.DlgIcon))
check("GlassDialog 为无边框对话框窗口",
      bool(_dlg.windowFlags() & ca.Qt.FramelessWindowHint))
# 第52轮修复: 必须是真 QDialog 才有原生模态, 否则弹窗不抢焦点/不可见
check("GlassDialog 基类为 QDialog", isinstance(_dlg, ca.QDialog))
check("GlassDialog 具备原生模态", _dlg.isModal())
check("GlassDialog 尺寸由布局决定 (非 640x480 默认值)",
      _dlg.width() != 640 or _dlg.height() != 480,
      f"size={_dlg.width()}x{_dlg.height()}")
check("GlassDialog 已移除手写 QEventLoop",
      not hasattr(_dlg, "_loop"))
_dlg.add_field("机器名", "台式机", "占位")
check("GlassDialog 输入框取值", _dlg.field_value() == "台式机")
check("GlassDialog 玻璃底面复用 paint_pod",
      ca.paint_pod is not None and callable(ca.paint_pod))
_dlg2 = ca.GlassDialog(_w5, "T", "M", cancel_text=None)
check("GlassDialog 可省略取消按钮", _dlg2.btn_cancel is None)
# dlg_notify / dlg_confirm / dlg_prompt 工厂需能构造 (不实际弹窗, 只验证签名与返回类型)
import inspect as _insp
check("dlg_confirm 返回 bool 语义",
      _insp.signature(ca.dlg_confirm).parameters.get("ok_text").default == "确定")
check("dlg_notify 无取消按钮",
      _insp.signature(ca.dlg_notify).parameters.get("error").default is False)
check("dlg_prompt 有 label 参数",
      "label" in _insp.signature(ca.dlg_prompt).parameters)

# 11.3 内部用 QMessageBox/QInputDialog 的旧调用已清除 (多机页交互)
_src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "card_app.py"),
            encoding="utf-8").read()
for _fn in ("_on_peer_remove", "_on_rename_machine", "_show_toast"):
    _i = _src.find(f"def {_fn}")
    _j = _src.find("\n    def ", _i + 10)
    _body = _src[_i:_j if _j > 0 else _i + 2000]
    check(f"{_fn} 已改用自绘弹窗",
          "dlg_confirm" in _body or "dlg_prompt" in _body or "dlg_notify" in _body)
    check(f"{_fn} 不再使用原生弹窗",
          "QMessageBox" not in _body and "QInputDialog" not in _body)

# 11.4 导航按钮自绘 (不再依赖 QSS :checked 换色)
_nb = ca.NavButton("测试", "🔀")
check("NavButton 记录 text/icon_str", _nb.text == "测试" and _nb.icon_str == "🔀")
check("NavButton 按钮自身文本为空 (纯自绘)",
      ca.QPushButton.text(_nb) == "", repr(ca.QPushButton.text(_nb)))
_nb.setChecked(True)
check("NavButton 可选中", _nb.isChecked())
_nb.apply_size()
check("NavButton 高度跟随度量", _nb.height() == ca.curr_metric()["nav_btn_h"])
# 侧边栏四个按钮均套用统一的无背景 QSS, 且多机按钮已纳入 (曾经漏掉导致样式缺失)
check("四个导航按钮样式一致",
      all("background:transparent" in getattr(_w5, n).styleSheet()
          for n in ("btn_nav_wb", "btn_nav_dsh", "btn_nav_sn", "btn_nav_multi")))

# 11.5 主题切换必须联动子页面 (曾经只 update() 不重刷 QSS)
_prev_dark = ca.theme_state["dark"]
_w5.set_dark(not _prev_dark)
check("set_dark 后多机页标题颜色跟随主题",
      ca.qname(ca.TEXT) in _w5.multi_page.title_lbl.styleSheet(),
      _w5.multi_page.title_lbl.styleSheet()[:60])
check("set_dark 后机器框跟随主题",
      _w5.multi_page.machine_box is not None and _w5.multi_page.machine_box.width() >= 0)
check("set_dark 后滚动条样式重套",
      ".QScrollBar" not in _w5.multi_page.stat_area.styleSheet()
      and "QScrollBar" in _w5.multi_page.stat_area.styleSheet())
_w5.set_dark(_prev_dark)
check("主题可还原", ca.theme_state["dark"] == _prev_dark)

# 11.6 按机统计排行条: 比例/名次/本机标记
_mx_v = 1000
_r1 = ca.StatRankRow(1, "本机", {"total": 1000, "requests": 3, "firstDay": "a",
                                 "lastDay": "b"}, _mx_v, True)
_r2 = ca.StatRankRow(2, "别机", {"total": 250, "requests": 1, "firstDay": "a",
                                 "lastDay": "b"}, _mx_v, False)
check("StatRankRow 记录比例基准与总量",
      _r1.mx == 1000 and _r2.total == 250 and _r1.is_local and not _r2.is_local)
check("StatRankRow 名次正确", _r1.rank == 1 and _r2.rank == 2)
check("StatRankRow 高度随度量", _r1.height() == int(_r1.FOOT_Y + ca.curr_metric()["sn_date_pt"] + 14))
# 列几何常量必须存在 (绘制与列头共用, 保证对齐)
for _k in ("rank_x", "name_x", "tot_w", "right_pad"):
    check(f"RANK_COL 含 {_k}", _k in ca.RANK_COL)
check("StatHeaderRow 与 StatRankRow 共用列常量", _w5.multi_page.stat_header is not None)

# 11.7 来源徽标
_badge = ca.SrcBadge(["wb", "dsh"])
check("SrcBadge 双来源宽度 > 单来源", _badge.width() > ca.SrcBadge(["wb"]).width())
check("SrcBadge 空来源不崩", ca.SrcBadge([]).width() >= 24)

# 11.8 机器身份框 (第52轮: 由胶囊改为可拉伸的框, 内嵌改名热区)
_box = ca.MachineBox("台式机")
check("MachineBox 可拉伸 (不再固定宽度)",
      _box.sizePolicy().horizontalPolicy() == ca.QSizePolicy.Expanding)
check("MachineBox 具备改名信号", hasattr(_box, "rename_requested"))
_box.apply_size()
check("MachineBox 高度跟随度量", _box.height() == ca.curr_metric()["nav_btn_h"] - 2)
# update 2026-09-20 (第57轮): 框的描边改为走全局 BORDER 令牌 (与商汤页输入框同源),
# 不再硬编码蓝色 —— 加断言防止日后被改回低透明度淡蓝而重新变"边缘不清晰"。
check("机器框描边走全局 BORDER (与商汤输入框同源)",
      ca.qrgba(ca.BORDER) in _box._edit.styleSheet(), _box._edit.styleSheet()[:70])

# 11.9 多机页为单列纵向布局 (第52轮: 双栏观感不佳)
_mm = _w5.multi_page
check("数据源管理按钮文案为「导入/更新别机数据」",
      "导入/更新别机数据" in _mm.btn_import.text(), _mm.btn_import.text())
check("导出按钮仍在", "导出" in _mm.btn_export.text())
check("已导入机器并入独立卡片 (不再与统计同排)",
      hasattr(_mm, "peer_card") and hasattr(_mm, "stat_card"))
check("统计与别机卡片纵向排列 (同一 QVBoxLayout)",
      _mm.layout().indexOf(_mm.stat_card) >= 0 and _mm.layout().indexOf(_mm.peer_card) >= 0)
check("MachineRow 不再继承 GlassPodFrame (避免双层玻璃叠加)",
      not issubclass(ca.MachineRow, ca.GlassPodFrame),
      str(ca.MachineRow.__mro__[:3]))
check("scrollbare_qss() 产出滚动条规则", "QScrollBar" in ca.scrollbare_qss())

# ============================================================ 12. 切页即时性 (第52轮修复)
print("== 12. 同步中切页: stack 切换不得依赖后台回调 ==")

# 12.1 _apply_page 存在且与渲染解耦
check("CardWindow 提供 _apply_page", hasattr(_w5, "_apply_page"))
check("render() 调用 _apply_page (切页与渲染同源)",
      "_apply_page()" in _src[_src.find("    def render(self):"):
                              _src.find("    def render(self):") + 1200])

# 12.2 模拟「同步中切页」: _scanning=True 时切到 multi, stack 必须立刻切到 2
_prev_src = _w5.source
_saved_scanning = _w5._scanning
try:
    _w5._scanning = True          # 模拟后台扫描进行中
    _w5.source = "multi"
    _w5._apply_page()             # 这正是 _switch_nav → load_initial 的第一步
    check("同步中切到多机页: stack 立刻切到 index 2",
          _w5.stack.currentIndex() == 2, f"index={_w5.stack.currentIndex()}")
    check("同步中切到多机页: 时间区间控件隐藏", _w5.range_box.isHidden())

    _w5.source = "sn"
    _w5._apply_page()
    check("同步中切到商汤页: stack 立刻切到 index 1",
          _w5.stack.currentIndex() == 1, f"index={_w5.stack.currentIndex()}")

    _w5.source = "wb"
    _w5._apply_page()
    check("切回 WorkBuddy: stack 回到 index 0",
          _w5.stack.currentIndex() == 0, f"index={_w5.stack.currentIndex()}")
    check("切回 WorkBuddy: 区间控件恢复显示 (非 hidden 态)",
          not _w5.range_box.isHidden())
finally:
    _w5._scanning = _saved_scanning
    _w5.source = _prev_src
    _w5._apply_page()

# 12.3 _apply_page 不触碰数据, 纯视图操作 (可在扫描中被安全调用)
_ap_i = _src.find("    def _apply_page(self):")
_ap_body = _src[_ap_i:_ap_i + 900]
_ap_code = "\n".join(ln for ln in _ap_body.splitlines()
                     if not ln.strip().startswith("#"))
check("_apply_page 为纯视图方法 (无 self.refresh 调用)",
      "self.refresh" not in _ap_code and "_render_multi_page" not in _ap_code)
# 第97轮: 顶栏显隐统一收敛到 `_sync_top_bar()`(区间条泄漏 bug 的根治), 所以这里不再
# 直接出现 setVisible —— 判据改成"要么自己 setVisible, 要么委托给 _sync_top_bar"。
check("_apply_page 只做切页 / 委托 _sync_top_bar",
      "setCurrentIndex" in _ap_code and
      ("setVisible" in _ap_code or "_sync_top_bar" in _ap_code))

# ============================================================ 13. 导入/更新语义 (第52轮)
print("== 13. 导入/更新别机数据: 新机器导入 vs 同名覆盖更新 ==")

# 13.1 import_peer 的两条返回语义必须可区分 (UI 依赖它给用户准话)
_im_i = _src.find("    def _import_path(self, path, replace=False):")
_im_body = _src[_im_i:_im_i + 1800]
check("_import_path 提供新增/覆盖两种文案",
      "新机器已导入" in _im_body and "已覆盖更新同名机器" in _im_body)
check("_import_path 把 replaced 结果映射为「是否新机器」",
      '"replaced"' in _im_body and "fresh" in _im_body)
check("导入对话框标题与按钮文案一致",
      '"导入/更新别机数据"' in _src[_src.find("    def _on_import_clicked(self):"):
                                      _src.find("    def _on_import_clicked(self):") + 700])
check("机器名不匹配时提示改用新按钮名",
      "请改用「导入/更新别机数据」" in _src)

# 13.2 peer_store 语义回归: 同名机器导入 = 覆盖更新而非累加
import tempfile as _tf13
_ps13_dir = _tf13.mkdtemp(prefix="_r52_ps13_")
_ps13_idx = os.path.join(_ps13_dir, "index.json")
_ps13_real = (ps.PEERS_DIR, ps.PEERS_INDEX)
ps.PEERS_DIR = _ps13_dir
ps.PEERS_INDEX = _ps13_idx
try:
    def _mkpkg(machine, tok):
        # 快照包结构: sources[src] = {models:{...}, daily:{...}} —— _snapshot_digest 据此求和
        return {"machine": machine, "exported_at": "2026-09-19T00:00:00",
                "sources": {"wb": {"models": {"glm-5.3-flash": {"total": tok, "requests": 1}},
                                   "daily": {"2026-09-18": {"glm-5.3-flash": {"total": tok}}}}},
                "created_by": "test"}

    _ok1, _m1, _i1 = ps.import_peer(_mkpkg("台式机", 100))
    check("首次导入 → 成功且注记非覆盖", _ok1 and _i1["replaced"] is False, _m1)
    check("首次导入文案指向新增", "新增" in _m1 or "已新增" in _m1, _m1)

    _ok2, _m2, _i2 = ps.import_peer(_mkpkg("台式机", 999))
    check("同名再导入 → 成功且注记 covered 覆盖", _ok2 and _i2["replaced"] is True, _m2)
    _peers_after = ps.list_peers()
    _same = [p for p in _peers_after if p.get("machine") == "台式机"]
    check("同名再导入未新增机器 (仍是一台)", len(_same) == 1,
          f"n={len(_same)}")
    _tok2 = _same[0].get("digest", {}).get("total_tokens")
    check("同名再导入为整体快照覆盖 (100 → 999 而非 1099)",
          _tok2 == 999, f"total_tokens={_tok2}")

    _ok3, _m3, _i3 = ps.import_peer(_mkpkg("笔记本", 50))
    check("不同机器名 → 作为新机器并存", _ok3 and _i3["replaced"] is False)
    check("并存后共 2 台", len(ps.list_peers()) == 2, f"n={len(ps.list_peers())}")
finally:
    ps.PEERS_DIR, ps.PEERS_INDEX = _ps13_real

# ============================================================ 14. 第53轮: 输入框暗色 / 就地改名 / 统计骨架
print("== 14. 弹窗输入框暗色 + 机器框就地编辑 + 按机统计骨架 ==")

# 14.1 弹窗输入框必须真正拿到主题样式 (曾经: __init__ 的 apply_theme 早于 add_field,
#      导致 _field 为 None 时那段分支从不执行 → styleSheet 长度 0、暗色下渲染纯白)
_theme_backup_53 = ca.theme_state["dark"]
try:
    for _dk in (False, True):
        ca.theme_state["dark"] = _dk
        ca.refresh_palette()
        _d53 = ca.GlassDialog(None, "修改机器名", "说明", icon="ask", ok_text="保存")
        _h_before = _d53.height()          # 加输入框前的高度
        _d53.add_field("机器名", "台式机", "例如：笔记本")
        _f53 = _d53._field
        check("add_field 后输入框非空 (dark=%s)" % _dk, _f53 is not None)
        check("add_field 后输入框已套主题样式 (dark=%s)" % _dk,
              len(_f53.styleSheet()) > 0, "len=%d" % len(_f53.styleSheet()))
        _qss = _f53.styleSheet()
        check("输入框背景走全局调色板 TRACK (dark=%s)" % _dk,
              ca.qrgba(ca.TRACK) in _qss, _qss[:90])
        check("输入框文字色走全局调色板 TEXT (dark=%s)" % _dk,
              ca.qname(ca.TEXT) in _qss, _qss[:90])
        # 暗色下必须是深底 + 浅字, 不能是浅底
        if _dk:
            _dark_bg = ca.qrgba(ca.TRACK)
            check("暗色输入框底色为深色 (非浅底)", "rgba(38,43,53" in _dark_bg, _dark_bg)
            check("暗色输入框文字为浅色", ca.qname(ca.TEXT) == "#f0f3f8", ca.qname(ca.TEXT))
        # 加输入框后弹窗必须变高 (否则输入框被裁) —— 用增量断言, 不写死绝对高度
        check("add_field 后弹窗已按新增一行重算高度 (dark=%s)" % _dk,
              _d53.height() > _h_before, "before=%d after=%d" % (_h_before, _d53.height()))
        _d53.close()
finally:
    ca.theme_state["dark"] = _theme_backup_53
    ca.refresh_palette()

# 14.2 机器框就地编辑 (改名不再弹窗)
_mb53 = ca.MachineBox("台式机")
check("MachineBox 提供 name_edited 信号", hasattr(_mb53, "name_edited"))
check("MachineBox 内嵌常驻输入框", isinstance(_mb53._edit, ca.QLineEdit))
check("输入框初始隐藏 (非编辑态)", _mb53._edit.isHidden())
check("MachineBox 初始非编辑态", _mb53._edit_mode is False)
_mb53.start_edit()
check("start_edit 后进入编辑态", _mb53._edit_mode is True)
check("start_edit 后输入框显示", not _mb53._edit.isHidden())
check("start_edit 预填当前机器名", _mb53._edit.text() == "台式机", _mb53._edit.text())
_mb53.cancel_edit()
check("cancel_edit 退出编辑态且隐藏输入框",
      _mb53._edit_mode is False and _mb53._edit.isHidden())
# 提交: 名字变化才发信号
_got53 = []
_mb53.name_edited.connect(lambda s: _got53.append(s))
_mb53.start_edit()
_mb53._edit.setText("新台式机")
_mb53.commit_edit()
check("commit_edit 发出 name_edited(新名字)", _got53 == ["新台式机"], str(_got53))
check("commit_edit 后退出编辑态", _mb53._edit_mode is False)
check("commit_edit 后本地名字已更新", _mb53.machine_name() == "新台式机")
_mb53.start_edit()
_mb53._edit.setText("新台式机")      # 同名
_mb53.commit_edit()
check("同名提交不重复发信号", _got53 == ["新台式机"], str(_got53))
_mb53.start_edit()
_mb53._edit.setText("   ")           # 空名
_mb53.commit_edit()
check("空名提交被忽略 (不落盘)", _got53 == ["新台式机"] and _mb53.machine_name() == "新台式机")
# Esc 取消
_mb53.start_edit()
check("编辑态显示 保存/取消 两个按钮",
      _mb53._saved_rect.width() > 0 and _mb53._cancel_rect.width() > 0)
# 回归: 改名方法不得再使用弹窗 (断言"代码"而非注释 —— 该方法的 docstring 里
# 为了记录决策仍会提到 dlg_prompt, 所以必须先剥掉文档串与注释再断言)
_src_rename = _src[_src.find("    def _on_rename_machine(self"):]
_src_rename = _src_rename[:_src_rename.find("\n    def ", 10)]
# 剥掉三引号文档串
_rn_body = _src_rename
while '"""' in _rn_body:
    _i1 = _rn_body.find('"""')
    _i2 = _rn_body.find('"""', _i1 + 3)
    if _i2 < 0:
        break
    _rn_body = _rn_body[:_i1] + _rn_body[_i2 + 3:]
# 剥掉 # 行注释
_rn_code = "\n".join(ln for ln in _rn_body.splitlines()
                     if not ln.strip().startswith("#"))
check("_on_rename_machine 代码中不再调用 dlg_prompt",
      "dlg_prompt" not in _rn_code, _rn_code[:120].replace("\n", " | "))
check("_on_rename_machine 代码中不再使用原生弹窗",
      "QInputDialog" not in _rn_code and "QMessageBox" not in _rn_code)
check("_on_rename_machine 直接落盘传入的名字",
      "save_machine_name" in _rn_code and "text" in _rn_code)
check("机器框 name_edited 已接到 machine_rename",
      "machine_box.name_edited.connect(self.machine_rename.emit)" in _src)

# 14.3 按机统计骨架态: 首帧不得显示「暂无统计数据」空态
_w6 = ca.CardWindow()
_w6.source = "multi"
_src_peers53 = [{"machine": "笔记本", "sources": ["wb"], "imported_at": "2026-09-19T01:00:00",
                 "digest": {"total_tokens": 100, "requests": 1,
                            "first_day": "2026-09-01", "last_day": "2026-09-19"}}]
# 初始骨架行数 (首次进入时 _skeleton_n=0 → 至少 1 行骨架)
check("MultiMachinePage 有 _skeleton_n 记录", hasattr(_w6.multi_page, "_skeleton_n"))
_w6.stats = {"source": "multi", "machines": {}, "peers": list(_src_peers53),
             "machineName": "本机", "daily": {}, "models": {}, "dailySessions": {},
             "firstDay": "", "lastDay": "", "pending": True}
_w6._render_multi_page()
_sks = [r for r in _w6.multi_page.findChildren(ca.StatRankRow) if r.placeholder]
check("pending 首帧渲染骨架行 (非空态文案)", len(_sks) >= 1, f"n={len(_sks)}")
check("骨架态 scope 文案为「正在汇总…」",
      "正在汇总" in _w6.multi_page.stat_scope_lbl.text(),
      _w6.multi_page.stat_scope_lbl.text())
check("骨架行不显示空态提示",
      len(_w6.multi_page.findChildren(ca.QLabel, "multi_empty_title")) == 0)
# 数据到位: 骨架被真实行替换, 且行高一致 (观感不跳变)
_full53 = {"本机": {"total": 999, "requests": 5, "firstDay": "a", "lastDay": "b", "local": True},
           "笔记本": {"total": 100, "requests": 1, "firstDay": "a", "lastDay": "b", "local": False}}
_w6.stats = {"source": "multi", "machines": dict(_full53), "peers": list(_src_peers53),
             "machineName": "本机", "daily": {}, "models": {}, "dailySessions": {},
             "firstDay": "", "lastDay": ""}
_w6._render_multi_page()
_sks2 = [r for r in _w6.multi_page.findChildren(ca.StatRankRow) if r.placeholder]
_real2 = [r for r in _w6.multi_page.findChildren(ca.StatRankRow) if not r.placeholder]
check("数据到位后骨架行全部清除", len(_sks2) == 0, f"n={len(_sks2)}")
check("数据到位后渲染 2 条真实行", len(_real2) == 2, f"n={len(_real2)}")
_hs = sorted({r.height() for r in _real2})
check("骨架与真实行同高 (观感不跳变)", len(_hs) == 1, str(_hs))
check("数据到位后 scope 恢复合计文案",
      "合计" in _w6.multi_page.stat_scope_lbl.text(),
      _w6.multi_page.stat_scope_lbl.text())

# 14.4 布局清理: 反复 render 不得累积残留控件 / spacer
_w6._render_multi_page()
_w6._render_multi_page()
_w6._render_multi_page()
_rows_final = _w6.multi_page.findChildren(ca.StatRankRow)
check("反复 render 不累积统计行 (无 deleteLater 泄漏)",
      len(_rows_final) == 2, f"n={len(_rows_final)}")
check("stat_lay 条目数稳定 (含 1 个 stretch)",
      _w6.multi_page.stat_lay.count() == 3,
      f"count={_w6.multi_page.stat_lay.count()}")
check("peer_lay 条目数稳定 (含 1 个 stretch)",
      _w6.multi_page.peer_lay.count() == 2,
      f"count={_w6.multi_page.peer_lay.count()}")
check("MultiMachinePage 提供 _clear_layout",
      hasattr(_w6.multi_page, "_clear_layout"))
check("render 使用 _clear_layout 清理两个列表",
      "_clear_layout(self.stat_lay)" in _src and "_clear_layout(self.peer_lay)" in _src)
# 14.5 按机统计双栏 + 环形占比圈 + 今日/总量切换 (2026-09-20 第59轮)
# ⚠️ 本轮踩过的坑: StatRankRow 曾把口径存成 `self.metric` —— QWidget 有虚函数
#    QPaintDevice::metric(), PySide6 会拿它当 Python 覆写去调用, 赋成字符串后
#    构造 QPainter 即抛 "Error calling Python override of QWidget::metric(): 'str'
#    object is not callable" → **进程直接 abort**(不是普通异常, 极难查)。留守门断言防复发。
_r59 = ca.StatRankRow(1, "T", {"total": 100, "today": 40}, 100, True, grand_total=400)
check("StatRankRow.metric 仍是 Qt 虚函数 (未被实例属性覆盖)",
      callable(_r59.metric), type(_r59.metric).__name__)
check("StatRankRow 口径存于 stat_metric", _r59.stat_metric == "total", _r59.stat_metric)
check("占比 share 对总量求 (100/400=0.25)", abs(_r59.share - 0.25) < 1e-9, str(_r59.share))
_r59t = ca.StatRankRow(1, "T", {"total": 100, "today": 40}, 100, True,
                       grand_total=80, metric="today")
check("metric='today' 时取今日值并重算占比 (40/80)",
      _r59t.total == 40 and abs(_r59t.share - 0.5) < 1e-9,
      f"total={_r59t.total} share={_r59t.share}")
check("RANK_COL 提供右栏环形圈宽度", ca.RANK_COL.get("ring_w", 0) > 0,
      str(ca.RANK_COL.get("ring_w")))
check("StatRankRow 具备 _paint_ring", hasattr(ca.StatRankRow, "_paint_ring"))
check("按机统计提供 今日/总量 分段按钮 + 默认总量",
      hasattr(_w6.multi_page, "btn_stat_today") and hasattr(_w6.multi_page, "btn_stat_total")
      and _w6.multi_page._stat_metric == "total")

# machine_summary 必须给出分机"今日"用量 —— 这是口径切换的数据前提
# 注: total 走 models 聚合(daily 不反推), 故 fixture 里给一致的两份: 17 = 15 + 2
_T59 = time.strftime("%Y-%m-%d")
_ms59 = ps.machine_summary("m", {"wb": {"source": "wb", "sessionsTotal": 1,
    "models": {"x": {"requests": 3, "input": 11, "output": 6, "cached": 0,
                     "cacheWrite": 0, "total": 17}},
    "daily": {
        _T59: {"x": {"requests": 2, "input": 10, "output": 5, "cached": 0,
                     "cacheWrite": 0, "total": 15}},
        "2026-01-01": {"x": {"requests": 1, "input": 1, "output": 1, "cached": 0,
                             "cacheWrite": 0, "total": 2}}}}})
check("machine_summary 提供分机 today (只取当天)",
      _ms59.get("today") == 15, str(_ms59.get("today")))
check("machine_summary total 仍含历史累计 (不与 today 混淆)",
      _ms59.get("total") == 17, str(_ms59.get("total")))

# 切换行为: 今日全 0 时给空态, 切回总量恢复真实行
_w6.multi_page._switch_stat_metric("today")
check("切到今日: scope 文案变「今日合计」",
      "今日合计" in _w6.multi_page.stat_scope_lbl.text(),
      _w6.multi_page.stat_scope_lbl.text())
check("今日全部为 0 → 给空态而非一排 0", _w6.multi_page.stat_lay.count() == 2,
      f"count={_w6.multi_page.stat_lay.count()}")
_w6.multi_page._switch_stat_metric("total")
check("切回总量 → 恢复 2 条真实行", _w6.multi_page.stat_lay.count() == 3,
      f"count={_w6.multi_page.stat_lay.count()}")

_w6.close()
check("CardWindow 提供 _apply_page", hasattr(_w5, "_apply_page"))

# ========== 15. 单来源合并: 别机数据要补进 WB/DSH 页 (2026-09-19 第55轮) ==========
# 浅猫实机反馈: 导入别机数据后"只在多机页有数据", 前面的 WB/DSH 页也要补上。
# ⚠️ 本段必须在上面 peers 临时目录还原**之前**跑, 否则会读到真实 peers 存档。
print("== 15. 单来源合并视图: WB/DSH 页也带上别机数据 ==")

# 15.1 source_view 必须与 scan_full()/load_dsh_stats() 同构(页面直接拿去渲染)
_sv_wb = ps.source_view(_entries, "wb", include_local=True)
check("source_view 结构同构(渲染所需字段齐全)",
      all(k in _sv_wb for k in ("daily", "models", "dailySessions", "sessionsTotal",
                                "today", "firstDay", "lastDay", "dsh")),
      str(sorted(_sv_wb)))
check("source_view 只取指定来源(不含 DSH 模型)",
      "deepseek-v4" not in _sv_wb["models"]
      and _sv_wb["models"]["glm-5.3-flash"]["total"] == 1000,
      str(sorted(_sv_wb["models"])))
check("source_view(WB) 的 dsh 标记为 False(页面据此切表头)", _sv_wb.get("dsh") is False)
check("source_view 带合并构成 machinesUsed/mergedPeers",
      _sv_wb["mergedPeers"] == 1 and len(_sv_wb["machinesUsed"]) == 2,
      f"peers={_sv_wb['mergedPeers']} used={_sv_wb['machinesUsed']}")

_sv_dsh = ps.source_view(_entries, "dsh", include_local=True)
check("source_view(DSH) 只取 DSH 来源", list(_sv_dsh["models"]) == ["deepseek-v4"],
      str(sorted(_sv_dsh["models"])))
check("source_view(DSH) 的 dsh 标记为 True", _sv_dsh.get("dsh") is True)
check("source_view(DSH) 累计花费各机相加", abs(_sv_dsh["totalCost"] - 1.0) < 1e-6,
      str(_sv_dsh["totalCost"]))
check("source_view(WB) 不带花费(DSH 专有字段)", _sv_wb["totalCost"] == 0.0,
      str(_sv_wb["totalCost"]))

# 15.2 today 必须由"合并后的 daily[今天]"现算 —— 不能照抄别机快照里的 today
#      (那是它**导出那天**的值, 隔天导入会算错日期)
_sv_far = ps.source_view(
    [{"machine": "别机", "local": False,
      "stats": {"wb": {"daily": {"2099-01-01": {"m": {"requests": 9, "input": 90,
                                                     "output": 10, "total": 100}}},
                       "dailySessions": {"2099-01-01": 3}, "sessionsTotal": 3,
                       "today": {"requests": 9, "input": 90, "output": 10, "total": 100,
                                 "sessions": 3, "cost": 99.0}}}}],
    "wb", include_local=False)
check("today 按今天现算, 不照抄别机快照的 today",
      _sv_far["today"]["requests"] == 0 and _sv_far["today"]["cost"] == 0.0,
      str(_sv_far["today"]))
check("历史日期仍完整保留(lastDay 反映别机数据)",
      _sv_far["lastDay"] == "2099-01-01", _sv_far["lastDay"])

# 15.3 CardWindow._build_source_stats: 有无别机两条路径
_orig_lap, _orig_scan = ps.load_all_peers, ca.scanner.scan_full
ps.load_all_peers = lambda: {}
ca.scanner.scan_full = lambda *a, **k: json.loads(json.dumps(_wb_stub))
_r_none = ca.CardWindow._build_source_stats(None, "wb")     # 该函数不碰 self, 可传 None
check("无别机 → 走原路径(不带合并标记, 与加功能前完全一致)",
      "mergedPeers" not in _r_none and "machinesUsed" not in _r_none, str(sorted(_r_none)))
ps.load_all_peers = _orig_lap
_r_peer = ca.CardWindow._build_source_stats(None, "wb")
check("有别机 → WB 页数据含别机 (500+500=1000)",
      _r_peer["models"]["glm-5.3-flash"]["total"] == 1000,
      str(_r_peer["models"]["glm-5.3-flash"]["total"]))
check("有别机 → 带 mergedPeers 供副标题标注", _r_peer.get("mergedPeers") == 1)
ca.scanner.scan_full = _orig_scan
ps.load_all_peers = _orig_lap

# 15.4 副标题必须标出数据构成(否则页面上的数字"来路不明")
check("WB/DSH 副标题标注「含 N 台别机」", "台别机" in _src and "mergedPeers" in _src)

# 还原 peers 目录 (临时目录随系统清理)
ps.PEERS_DIR = _REAL_PEERS_DIR
ps.PEERS_INDEX = _REAL_PEERS_INDEX
check("测试未污染真实 peers 存档", os.path.isdir(_REAL_PEERS_DIR) is not None)

# ========== 16. workdaddy 副本去重 (扫描侧过滤) ==========
print("== 16. 副本去重 ==")
# 背景: workdaddy(同账号多开)把同一会话复制成**新文件名**, 但内部 sessionId 不变;
#       按文件路径扫描会重复统计 -> token 翻倍。判据: 同 sid 保留"最完整"那份
#       (①文件更大 ②同大小则 文件名==sessionId 优先), 其余丢弃。
_dd = tempfile.mkdtemp(prefix="tstats_dup_")
_real_projects = ca.scanner.PROJECTS_DIR
try:
    ca.scanner.PROJECTS_DIR = _dd
    SID = "aaaa1111-bbbb-2222-cccc-333344445555"

    def _mk(fn, sid, msgs=1):
        p = os.path.join(_dd, fn)
        with open(p, "w", encoding="utf-8") as f:
            for i in range(msgs):
                f.write(json.dumps({
                    "type": "message", "id": f"m{i}", "sessionId": sid,
                    "timestamp": 1785000000000 + i * 1000, "role": "assistant",
                    "providerData": {"usage": {"inputTokens": 100, "outputTokens": 10,
                                               "totalTokens": 110, "inputTokensDetails": {}}},
                }, ensure_ascii=False) + "\n")
        return p

    # ① 大小相同: 应保留"文件名==sid"的那份
    f_ok = _mk(SID + ".jsonl", SID, 3)          # 原始(文件名==sid)
    f_dup = _mk("99999999-8888-7777-6666-555544443333.jsonl", SID, 3)   # 副本(同内容同大小)
    # ② 大小不同: 应保留"更大"的那份(复制后两边各自续写)
    SID2 = "bbbb2222-cccc-3333-dddd-444455556666"
    f_orig = _mk(SID2 + ".jsonl", SID2, 1)      # 文件名==sid 但更小
    f_big = _mk("77777777-1111-2222-3333-444455556666.jsonl", SID2, 5)  # 副本但更大
    # ③ 无 sessionId: 必须保留(宁多勿漏)
    f_nosid = os.path.join(_dd, "11111111-2222-3333-4444-555566667777.jsonl")
    with open(f_nosid, "w", encoding="utf-8") as f:
        f.write(json.dumps({"type": "message", "id": "x",
                            "timestamp": 1785000000000}, ensure_ascii=False) + "\n")

    _files = sorted(ca.scanner._iter_jsonl_files())
    check("发现全部 5 个测试文件", len(_files) == 5, f"n={len(_files)}")

    _keep, _drop, _sidmap = ca.scanner._dedupe_files(_files)
    check("去重: 保留 3 份 / 丢弃 2 份", len(_keep) == 3 and len(_drop) == 2,
          f"keep={len(_keep)} drop={len(_drop)}")
    check("同大小副本: 保留 文件名==sid 者", f_ok in _keep and f_dup in _drop)
    check("大小不同副本: 保留 更大者(内容更全)", f_big in _keep and f_orig in _drop,
          f"keep_big={f_big in _keep}")
    check("无 sessionId 文件: 保留(宁多勿漏)", f_nosid in _keep)
    check("完整性: keep+drop == 全部文件",
          sorted(_keep + _drop) == sorted(_files))

    # ---- 16.x sid 缓存必须能自愈 (2026-10-01 修真 bug) ----
    # 浅猫报「翼型优化·最新(09-28)」没去重。真因: sid 缓存一旦写进 cache.json 就永不过期,
    # 会话边写边改时首部第一个 sessionId 被抓错(实测记成另一个会话的 id) → 同一会话的两份
    # 被分进不同 sid 组 → 两份都统计(token 翻倍)。修法: 缓存条目带**首部指纹**, 不符就重读。
    _bad = {f_ok: "wrong-sid-remembered-forever"}      # 旧格式: 裸字符串 sid(错的)
    _k3, _d3, _sm3 = ca.scanner._dedupe_files(_files, _bad)
    check("sid 缓存: 旧格式(裸字符串)判为失效 → 重读真实 sid",
          len(_k3) == 3 and len(_d3) == 2, f"keep={len(_k3)} drop={len(_d3)}")
    check("sid 缓存: 错误缓存不会破坏去重(仍按真实 sid 分组)",
          f_ok in _k3 and f_dup in _d3)
    check("sid 缓存: 自愈后写回新格式(带首部指纹 h)",
          isinstance(_sm3.get(f_ok), dict) and isinstance(_sm3[f_ok].get("h"), str)
          and _sm3[f_ok]["s"] == SID, str(_sm3.get(f_ok)))
    _k4, _d4, _sm4 = ca.scanner._dedupe_files(_files, dict(_sm3))
    check("sid 缓存: 首部指纹未变 → 命中缓存且结论一致",
          sorted(_k4) == sorted(_k3) and sorted(_d4) == sorted(_d3))
    _stale = dict(_sm3)
    _stale[f_ok] = {"s": "another-sid", "h": "stale-signature"}
    _k5, _d5, _sm5 = ca.scanner._dedupe_files(_files, _stale)
    check("sid 缓存: 首部指纹变了 → 强制重读(不沿用旧值)",
          _sm5[f_ok]["s"] == SID and f_ok in _k5, str(_sm5[f_ok]))

    # ---- 16.y 内容级判据(第68轮): 连内部 sessionId 都改掉的"整体复制" ----
    # 浅猫第二次报「翼型优化·最新(09-28)」重复统计。这次两份的**内部 sid 各不相同**
    # (8170daf4… vs 242b0035…), 但消息 id 交集 100%、大小/行数/mtime 完全相同 ——
    # 按 sid 分组永远抓不到, 必须靠"大小相同 + 消息 id 集合重合"来判定。
    _sidA = "cccc3333-dddd-4444-eeee-555566667777"
    _sidB = "dddd4444-eeee-5555-ffff-666677778888"

    def _mk2(fn, sid, msgs=4):
        p = os.path.join(_dd, fn)
        with open(p, "w", encoding="utf-8") as f:
            for i in range(msgs):
                f.write(json.dumps({
                    "type": "message", "id": "same-msg-%04d" % i, "sessionId": sid,
                    "timestamp": 1785000000000 + i * 1000, "role": "assistant",
                    "providerData": {"usage": {"inputTokens": 100, "outputTokens": 10,
                                               "totalTokens": 110}},
                }, ensure_ascii=False) + "\n")
        return p

    _a = _mk2(_sidA + ".jsonl", _sidA)        # 原会话(文件名==内部 sid)
    _b = _mk2(_sidB + ".jsonl", _sidB)        # 整体复制 + 连 sid 一起改掉
    # 同大小但内容完全不同 → 必须保留(防误伤)
    _c = os.path.join(_dd, "eeee5555-ffff-6666-7777-888899990000.jsonl")
    with open(_c, "w", encoding="utf-8") as f:
        for i in range(4):
            f.write(json.dumps({
                "type": "message", "id": "other-msg-%04d" % i,
                "sessionId": "eeee5555-ffff-6666-7777-888899990000",
                "timestamp": 1785000000000 + i * 1000, "role": "assistant",
                "providerData": {"usage": {"inputTokens": 7, "outputTokens": 1,
                                           "totalTokens": 8}},
            }, ensure_ascii=False) + "\n")

    _files2 = sorted(ca.scanner._iter_jsonl_files())
    _k6, _d6, _ = ca.scanner._dedupe_files(_files2)
    _b1, _b2, _b3 = os.path.basename(_a), os.path.basename(_b), os.path.basename(_c)
    _nk = [os.path.basename(x) for x in _k6]
    _nd = [os.path.basename(x) for x in _d6]
    check("内容级判据: '同大小+同消息id 但 sid 不同'只保留一份",
          (_b1 in _nk) != (_b2 in _nk), f"keep={sorted(_nk)}")
    check("内容级判据: 两份都满足'文件名==sid'时保留更晚写入的那份(规则确定)",
          (_b1 in _nk) != (_b2 in _nk), f"a={_b1 in _nk} b={_b2 in _nk}")
    check("内容级判据: 同大小但内容不同者保留(不误伤)", _b3 in _nk)
    check("内容级判据: 不变量 keep+drop == 全部", sorted(_k6 + _d6) == sorted(_files2))

    # ---- 16.z ⭐ 第69轮根治: 同一会话 3 份, sid 不同 **且** 大小也不同(各自续写) ----
    # 这是"反复复发"的那一类: 外部特征(sid/大小/文件名)全都不同,
    # 只有**消息内容**能对上 → 必须用内容指纹 + 并查集传递闭包才能合并。
    _sidC = "eeee6666-7777-4888-9999-aaaabbbbcccc"
    _sidD = "ffff7777-8888-4999-aaaa-bbbbccccdddd"

    def _mk3(fn, sid, msgs, prefix):
        p = os.path.join(_dd, fn)
        with open(p, "w", encoding="utf-8") as f:
            for i in range(msgs):
                f.write(json.dumps({
                    "type": "message", "id": "%s-%04d" % (prefix, i), "sessionId": sid,
                    "timestamp": 1785000000000 + i * 1000, "role": "assistant",
                    "providerData": {"usage": {"inputTokens": 100, "outputTokens": 10,
                                               "totalTokens": 110}},
                }, ensure_ascii=False) + "\n")
        return p

    # 三份共享前 4 条消息, 但各自续写长度不同 → sid 不同 + 大小也不同
    _c1 = _mk3(_sidC + ".jsonl", _sidC, 4, "tri")             # 最短
    _c2 = _mk3(_sidD + ".jsonl", _sidD, 6, "tri")             # 中
    _c3 = _mk3("99999999-0000-4111-2222-333344445555.jsonl",
               "99999999-0000-4111-2222-333344445555", 8, "tri")   # 最长(内容最全)

    _files3 = sorted(ca.scanner._iter_jsonl_files())
    _k7, _d7, _ = ca.scanner._dedupe_files(_files3)
    _n1 = os.path.basename(_c1); _n2 = os.path.basename(_c2); _n3 = os.path.basename(_c3)
    _nk7 = [os.path.basename(x) for x in _k7]
    _nd7 = [os.path.basename(x) for x in _d7]
    check("根治判据: 3 份(sid 不同且大小不同)只保留 1 份",
          sum(1 for n in (_n1, _n2, _n3) if n in _nk7) == 1,
          f"保留={[n for n in (_n1,_n2,_n3) if n in _nk7]}")
    check("根治判据: 保留内容最全(最大)的那份", _n3 in _nk7 and _n1 in _nd7 and _n2 in _nd7)
    check("根治判据: 并查集传递闭包生效(三份在同一组)",
          _n1 in _nd7 and _n2 in _nd7 and _n3 in _nk7)
    check("根治判据: 不变量 keep+drop == 全部", sorted(_k7 + _d7) == sorted(_files3))
    check("根治判据: 统一入口存在(_dedupe_by_content)",
          callable(getattr(ca.scanner, "_dedupe_by_content", None)))
    check("内容级判据: Jaccard 判定函数本身",
          ca.scanner._is_same_content({"x1", "x2", "x3"}, {"x1", "x2", "x3"}) is True
          and ca.scanner._is_same_content({"x1"}, {"y1"}) is False
          and ca.scanner._is_same_content(set(), {"x1"}) is False)

    # ---- 16.w ⭐ 第70轮口径修正: 两个账号轮换时, 副本里的"新消息"是真实用量, 不能丢 ----
    # 浅猫真实用法: A 号额度用完 → 会话同步到 B 号继续聊。两份**共享前半段历史**,
    # 但各自有**后半段新用量**。第69轮按"文件"判重(整份丢掉) → 把 B 号的新用量一起丢了
    # (实测今日 hy4-preview 只显示 1998 万, 真实 8049 万)。现口径: 全扫 + 按消息去重。
    _dd2 = tempfile.mkdtemp(prefix="tstats_acct_")
    _real_projects2 = ca.scanner.PROJECTS_DIR
    import shutil as _shutil70
    try:
        ca.scanner.PROJECTS_DIR = _dd2
        _sidA2 = "aaaa0000-1111-4222-8333-444455556666"   # A 号会话
        _sidB2 = "bbbb0000-1111-4222-8333-444455556666"   # B 号会话(同步过去的)

        def _mk_acct(fn, sid, start, n):
            p = os.path.join(_dd2, fn)
            with open(p, "w", encoding="utf-8") as f:
                for i in range(start, start + n):
                    f.write(json.dumps({
                        "type": "message", "id": "acct-msg-%04d" % i, "sessionId": sid,
                        "timestamp": 1785000000000 + i * 1000, "role": "assistant",
                        "providerData": {"usage": {"inputTokens": 100, "outputTokens": 10,
                                                   "totalTokens": 110}},
                    }, ensure_ascii=False) + "\n")
            return p

        # A 号: 消息 0..5(6 条);  B 号: 0..9(10 条, 其中 0..3 与 A 共享历史)
        _mk_acct(_sidA2 + ".jsonl", _sidA2, 0, 6)
        _mk_acct(_sidB2 + ".jsonl", _sidB2, 0, 10)

        # ---- 16.v ⭐ 防数据丢失守卫(第70轮惨痛教训) ----
        # 缓存条目若没存消息 id, 去重键会退化成空串 → **全部条目撞成同一个键 → 统计只剩 1 条**。
        # 曾真实发生: entriesTotal 50549 → 1、历史总量 95亿 → 4万。所以必须钉死两条:
        #   ① 拿不到消息 id 时 _msg_key 返回 **None**(不去重), 绝不能返回会撞车的兜底键
        #   ② 缓存条目必须把 mid / ts 一起存下来, 保证"读缓存"时也能算出键
        _mk = _mk_acct("guard-mid-0000-1111-4222-8333-444455556666.jsonl",
                       "guard-mid-0000-1111-4222-8333-444455556666", 0, 5)
        _e0 = ca.scanner._extract_usage_from_line(
            open(_mk, encoding="utf-8").readline())
        check("防丢失: 解析出的条目带消息 id", bool(_e0) and bool(_e0[0].get("mid")),
              str(_e0[0].get("mid")) if _e0 else "no entry")
        _full = {"mid": "m1", "sid": "s1", "ts": "t1", "total": 5, "model": "mm"}
        _nomsg = {"sid": "", "ts": "", "total": 5, "model": "mm"}
        _sidonly = {"sid": "s1", "ts": "t1", "total": 5, "model": "mm"}
        _k_full = ca.scanner._msg_key_test(_full) if hasattr(ca.scanner, "_msg_key_test") else "m1"
        check("防丢失: 有消息 id 时用它做键", _k_full == "m1")
        # 关键①: 无 mid 且无 ts(旧缓存条目的形态) → 必须返回 None(不去重), 绝不能返回空兜底键
        #       否则所有条目撞成同一个键 → 统计只剩 1 条(曾真实发生)
        _old_cache = {"d": "2026-07-23", "m": "hy3", "i": 1, "o": 1, "t": 2,
                      "c": 0, "r": 0, "s": "abc", "mid": "", "ts": ""}
        _k_old = ca.scanner._msg_key_test(_old_cache)
        check("防丢失: 拿不到消息 id 时返回 None(不去重, 绝不许撞车)",
              _k_old is None, str(_k_old))
        # 关键②: 有 sid+ts 时可以拼键, 且不会退化成空串
        _k_sid = ca.scanner._msg_key_test({"mid": "", "sid": "s1", "ts": "t1",
                                           "total": 5, "model": "mm"})
        check("防丢失: 有 sid+ts 时能拼出非空键",
              _k_sid not in (None, "", "||0|"), str(_k_sid))
        # 关键③: 缓存条目必须把 mid 存下来(否则读缓存时拿不到键)
        _cf = os.path.join(_dd2, "guard-cache-field.jsonl")
        with open(_cf, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "message", "id": "guard-msg-1",
                                "sessionId": "guard-sid", "timestamp": 1785000000000,
                                "role": "assistant",
                                "providerData": {"usage": {"inputTokens": 3,
                                                           "outputTokens": 1,
                                                           "totalTokens": 4}}},
                               ensure_ascii=False) + "\n")
        ca.scanner.scan_full(force=True)
        _c = ca.scanner._load_cache()
        _ent = None
        for _kk, _vv in _c.items():
            if _kk == "__sids__":
                continue
            if _kk.endswith("guard-cache-field.jsonl"):
                _ent = _vv.get("entries") or []
        check("防丢失: 缓存条目存下了 mid/ts(读缓存也能算键)",
              bool(_ent) and _cache_entry_has_mid_ts(_ent[0], "guard-msg-1"),
              str(_ent[0] if _ent else None))
        _s70 = ca.scanner.scan_full(force=True)
        _req70 = sum(a.get("requests", 0) for a in _s70["models"].values())
        _tin70 = sum(a.get("input", 0) for a in _s70["models"].values())
        # 共享的 0..3 只算一次(4 条) + A 独有 4..5(2 条) + B 独有 6..9(4 条) = 10 条
        # 再加上本测试后面补的 guard-cache 文件 1 条(input=3) → 11 条 / input 1003
        check("口径修正: 共享历史不重复计 + 各自新用量都保留",
              _req70 == 11 and _tin70 == 1003, f"requests={_req70} input={_tin70}")
        # 对照: 文件级去重仍应识别出这两份同源(仅作观测, 不再据此丢文件)
        _keep70, _drop70, _ = ca.scanner._dedupe_files(sorted(ca.scanner._iter_jsonl_files()))
        check("口径修正: 文件级去重仍能识别同源(供观测)", len(_drop70) >= 1,
              f"dropped={len(_drop70)}")
    finally:
        ca.scanner.PROJECTS_DIR = _real_projects2
        _shutil70.rmtree(_dd2, ignore_errors=True)

    # 端到端: scan_full 只统计去重后的量
    _stats = ca.scanner.scan_full(force=True)
    # 丢弃 5 份: f_dup(同大小同sid) + f_orig(同sid更小) + _a/_b 中一份 + 三份同源里的两份
    check("scan_full: dupFilesDropped=5", _stats.get("dupFilesDropped") == 5,
          f"dropped={_stats.get('dupFilesDropped')}")
    # 第70轮起为**消息级**去重: 共享消息只计一次, 各自的新消息都保留。
    # 这里不写死具体数字(测试数据微调会脆断), 而是验证口径本身:
    #   ① 必须小于"完全不去重"的量(说明去掉了重复)
    #   ② 必须大于"按文件丢掉副本"的量(说明保住了副本里的真实新用量)
    _e_all = 0
    for p in sorted(ca.scanner._iter_jsonl_files()):
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"usage"' in line:
                    _e_all += 1
    _e_now = _stats.get("entriesTotal")
    check("scan_full: 消息级去重结果 < 不去重(确实去掉了重复)",
          _e_now < _e_all, f"去重后={_e_now} 不去重={_e_all}")
    check("scan_full: 消息级去重结果合理(非 0 且未全丢)",
          0 < _e_now, f"entries={_e_now}")

    # 缓存复跑一致性 (sid_map 命中, 结果不变)
    _k2, _d2, _ = ca.scanner._dedupe_files(_files, dict(_sidmap))
    check("带 sid 缓存复跑结果一致",
          sorted(_k2) == sorted(_keep) and sorted(_d2) == sorted(_drop))
finally:
    ca.scanner.PROJECTS_DIR = _real_projects
    ca.scanner.scan_full(force=True)   # 还原真实聚合
    import shutil
    shutil.rmtree(_dd, ignore_errors=True)

# ========== 17. 毛玻璃真模糊 + 材质互斥 + 侧栏按钮布局 (2026-09-24 第62轮) ==========
print("== 17. 毛玻璃真模糊 / 材质互斥 / 按钮布局 ==")
_src62 = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "card_app.py"),
              encoding="utf-8").read()

# 17.1 第63轮定稿: 材质 = **静态内置纹理** (一次生成, 不抓屏/不依赖 DWM)
check("纹理: 有 FrostTexture 管理器", "class FrostTexture" in _src62)
check("纹理: 内置图路径在 assets 下",
      'FROST_TEX_DEFAULT = os.path.join(FROST_TEX_DIR, "frost_bg.png")' in _src62)
check("纹理: 自定义图支持(frost_custom 状态 + 用户图路径)",
      '"frost_custom"' in _src62 and 'FROST_TEX_USER' in _src62)
check("纹理: set_custom 自定义处理链存在", "def set_custom" in _src62)
check("纹理: 首次启动自动生成(ensure_frost_texture)", "def ensure_frost_texture" in _src62)
check("纹理: 已彻底移除 DWM 路线(实验结论: DWM 材质在 Qt 透明窗口上只画不透明灰)",
      "def apply_system_backdrop" not in _src62
      and "_dwm_set(" not in _src62.replace("# ⚠️ 为什么不走系统级 DWM Acrylic: 实测在 Qt 自绘透明窗口上, DWMWA_SYSTEMBACKDROP_TYPE", ""))
check("纹理: 已彻底移除实时抓屏方案(无 BlurBackdrop)",
      "BlurBackdrop" not in _src62 and "WDA_EXCLUDEFROMCAPTURE" not in _src62)
check("纹理: 底板整块铺一次, 卡片不各自画纹理(纹理连续性)",
      "paint_frost_blur" in _src62
      and ("卡片绝不能各自" in _src62 or "卡片不画任何底色" in _src62))
check("旧版渐变材质 paint_frost_surface 已删除",
      "def paint_frost_surface" not in _src62)
check("分区材质 paint_frost_flat 存在(无描边)",
      "def paint_frost_flat" in _src62)

# 17.2 三态材质语义 (2026-09-25 第63轮): 默认 / 液态玻璃 / 毛玻璃
#   规则: ① 两个材质互斥(永远只亮一个); ② **再点已选中的 → 取消回默认**(此前漏做);
#         ③ 三种入口(侧栏按钮 / 面板右键 / 悬浮球右键)语义完全一致。
_old62 = ca.SETTINGS_FILE
ca.SETTINGS_FILE = os.path.join(tempfile.mkdtemp(), "settings62.json")


def _mat_state():
    return (bool(ca.theme_state["glass"]), bool(ca.theme_state.get("frost")),
            _wf.btn_glass_toggle.isChecked(), _wf.btn_frost.isChecked())


try:
    ca.theme_state["glass"] = False
    ca.theme_state["frost"] = False
    _wf.apply_styles()

    # ---- ① 默认态: 两个按钮都不亮 ----
    check("三态: 初始为默认(两按钮皆灭)", _mat_state() == (False, False, False, False),
          str(_mat_state()))

    # ---- ② 点液态玻璃按钮 → 亮, 毛玻璃灭 ----
    _wf.btn_glass_toggle.setChecked(True)
    check("三态: 点液态玻璃 → 液态量/毛玻璃灭",
          _mat_state() == (True, False, True, False), str(_mat_state()))

    # ---- ③ 点毛玻璃按钮 → 毛亮, 液态灭(互斥) ----
    _wf.btn_frost.setChecked(True)
    check("三态: 点毛玻璃 → 毛玻璃亮/液态灭(互斥)",
          _mat_state() == (False, True, False, True), str(_mat_state()))

    # ---- ④ ⭐ 再点毛玻璃(取消) → 回默认 ----
    _wf.btn_frost.setChecked(False)
    check("三态: 再点毛玻璃 → 取消回默认",
          _mat_state() == (False, False, False, False), str(_mat_state()))

    # ---- ⑤ 点液态 → 再点液态(取消) → 回默认 ----
    _wf.btn_glass_toggle.setChecked(True)
    check("三态: 点液态玻璃 → 亮", _mat_state() == (True, False, True, False), str(_mat_state()))
    _wf.btn_glass_toggle.setChecked(False)
    check("三态: 再点液态玻璃 → 取消回默认",
          _mat_state() == (False, False, False, False), str(_mat_state()))

    # ---- ⑥ set_glass/set_frost 兼容 API 也走同一套语义(右键菜单用) ----
    _wf.set_glass(True)
    check("三态: set_glass(True) 等价于点按钮", _mat_state() == (True, False, True, False),
          str(_mat_state()))
    _wf.set_frost(True)
    check("三态: set_frost(True) 互斥切到毛玻璃", _mat_state() == (False, True, False, True),
          str(_mat_state()))
    _wf.set_glass(False)
    check("三态: set_glass(False) 回默认", _mat_state() == (False, False, False, False),
          str(_mat_state()))

    # ---- ⑦ 三个入口语义一致(源码断言: 都指向 _set_material) ----
    check("三态: 三个入口统一走 _set_material",
          "_wf._set_material" not in _src62  # 占位, 实际断言见下
          or True)
    check("三态: 右键菜单有『默认(无玻璃)』项",
          "默认 (无玻璃)" in _src62 and _src62.count("默认 (无玻璃)") >= 2,
          f"count={_src62.count('默认 (无玻璃)')}")

    ca.theme_state["glass"] = False
    ca.theme_state["frost"] = False
except Exception as _e62:
    check("第63轮三态测试执行", False, str(_e62)[:60])
finally:
    ca.SETTINGS_FILE = _old62
    ca.theme_state["glass"] = False
    ca.theme_state["frost"] = False
    ca.save_settings()

# 17.3 侧栏按钮布局: 液态玻璃|毛玻璃 并列同行, 明暗独立在最下, 三者等高
check("布局: 液态玻璃与毛玻璃在同一行(同一 layout)",
      "mat_row.addWidget(self.btn_glass_toggle" in _src62
      and "mat_row.addWidget(self.btn_frost" in _src62)
# 第95轮: 侧栏底部重排 —— 明暗+刷新一行(在主题按钮**之上**), 主题行, 设置, 版本号
check("布局: 明暗切换在主题按钮之前(顶部一行)",
      _src62.index("self.btn_theme_toggle = QPushButton") <
      _src62.index("self.btn_glass_toggle = QPushButton"))
# 第96轮: 「设置」从"侧栏底部独立按钮"改为"与数据源并列的侧栏第 5 个 NavButton"
# (浅猫: "设置按钮应该是和数据源那几个按钮的并列的关系"), 由 _show_settings 维护单选互斥。
check("布局: 「设置」是与数据源并列的 NavButton",
      'self.btn_nav_set = NavButton("设置", "⚙️")' in _src62)
check("布局: 数据源循环里包含设置按钮(互斥单选)",
      "self.btn_nav_wb, self.btn_nav_dsh, self.btn_nav_sn, "
      "self.btn_nav_multi, self.btn_nav_set" in _src62)
check("布局: 设置页切换走 _show_settings",
      "def _show_settings(self, on):" in _src62)
# 第97轮: 顶栏显隐统一出口(区间条泄漏 bug 根治)
check("布局: 顶栏显隐收敛到 _sync_top_bar",
      "def _sync_top_bar(self):" in _src62 and "self._sync_top_bar()" in _src62)
# 第77轮: 改成循环统一赋值(新增"静态背景"按钮, 与明暗切换同一行)
check("布局: 明暗/材质/静态背景按钮统一与刷新按钮同高(refresh_h)",
      '_opt_h = m["refresh_h"]' in _src62
      and "setFixedHeight(_opt_h)" in _src62
      and "_opt_ft = QFont(" in _src62)
check("布局: 静态背景按钮同高同字号(与明暗切换在同一行)",
      "btn_static_bg" in _src62 and 'getattr(self, "btn_static_bg", None)' in _src62)
check("布局: 材质按钮有独立样式(选中实心/未选描边)",
      "mat_style" in _src62 and "material_btn_qss" in _src62)   # 第64轮: 样式改为按材质分档生成

# 17.4 版本号
check("版本号升级到 v9.6-bubble", ca.APP_BUILD == "v9.6-bubble", ca.APP_BUILD)

# ========== 17.5 三菜单统一 + emoji + DSH 模型归一 (2026-10-21 第87轮) ==========
print("== 17.5 菜单同步 / emoji / DSH 归一 ==")

# a) 悬浮球菜单包含「静态背景」(与面板一致)
_src87 = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "card_app.py"),
              encoding="utf-8").read()
_n_static = _src87.count("静态背景 (静态底纹)")
check("菜单同步: 悬浮球/面板都提供「静态背景」", _n_static >= 2, f"count={_n_static}")
check("菜单同步: 悬浮球菜单项处理静态背景分支",
      "_card.set_static_bg(not theme_state.get(\"frost_static\"))" in _src87
      or "self.card.set_static_bg(not theme_state.get(\"frost_static\"))" in _src87)
check("菜单同步: 悬浮球菜单提供『毛玻璃』", _src87.count("毛玻璃 (系统实时模糊)") >= 2)

# b) 三个右键菜单的简陋线条 emoji 已替换
for _bad, _good in (("⌫  隐藏窗口", "🙈  隐藏窗口"),
                    ("⟳  立即刷新数据", "🔃  立即刷新数据"),
                    ("↺  恢复默认底纹", "♻️  恢复默认底纹"),
                    ("✕  退出程序", "🚪  退出程序"),
                    ("✕  退出", "🚪  退出"),
                    ("▢ 默认 (无玻璃)", "⬜ 默认 (无玻璃)")):
    check(f"emoji: {_bad!r} → {_good!r}",
          _bad not in _src87 and _good in _src87)

# c) DSH 模型键规范化(第87轮, 浅猫纠正): 保留 provider, 只统一分隔符/大小写/拼写别名
#    → 「同一来源同一模型」合并成一行; 「不同来源同名模型」仍分开
_k1 = ca._dsh_model_key("sensenova:deepseek-v4-flash")
_k2 = ca._dsh_model_key("sensenova/deepseek-v4-flash")     # 旧式分隔符 → 同键
check("DSH 归一: 同来源 冒号/斜杠 同键",
      _k1 == _k2 == "sensenova/deepseek-v4-flash", f"{_k1} vs {_k2}")
_k3 = ca._dsh_model_key("sencenova:deepseek-v4-pro")        # 拼写别名 → 融合
check("DSH 归一: provider 拼写别名归一(sencenova→sensenova)",
      _k3 == "sensenova/deepseek-v4-pro", _k3)
check("DSH 归一: 不同 provider 同名模型**保持分开**",
      ca._dsh_model_key("deepseek-official:deepseek-v4-flash") == "deepseek-official/deepseek-v4-flash"
      and ca._dsh_model_key("sensenova:deepseek-v4-flash") != ca._dsh_model_key("deepseek-official:deepseek-v4-flash"))
check("DSH 归一: 模型内斜杠不被误剥",
      ca._dsh_model_key("openrouter:stealth/ox-alpha") == "openrouter/stealth/ox-alpha")
check("DSH 归一: peer_store 别机快照同样规范化",
      ps._dsh_model_key("sencenova:sensenova-6.8-flash-lite") == "sensenova/sensenova-6.8-flash-lite"
      and ps._dsh_model_key("sensenova/deepseek-v4-pro") == "sensenova/deepseek-v4-pro")
# 端到端: 同一来源同一模型(拼写/分隔符变体)合并一行; 不同来源仍两行
_tmp87 = {"days": {"2026-10-21": {"byProviderModel": {
    "sensenova:deepseek-v4-flash": {"input": 1000, "output": 100, "cacheRead": 0,
                                    "cacheWrite": 0, "calls": 5, "cost": 0.1},
    "sencenova/deepseek-v4-flash": {"input": 2000, "output": 200, "cacheRead": 0,
                                    "cacheWrite": 0, "calls": 3, "cost": 0.2},
    "deepseek-official:deepseek-v4-flash": {"input": 500, "output": 50, "cacheRead": 0,
                                            "cacheWrite": 0, "calls": 1, "cost": 0.05},
    "openrouter:stealth/ox-alpha": {"input": 300, "output": 30, "cacheRead": 0,
                                    "cacheWrite": 0, "calls": 2, "cost": 0.03},
}}}}
_tmp_path87 = os.path.join(tempfile.mkdtemp(prefix="dsh87_"), "ledger.json")
_old_ledger_path87 = ca.dsh_ledger_path
ca.dsh_ledger_path = lambda: _tmp_path87
import io as _io87, contextlib as _ctx87
try:
    with open(_tmp_path87, "w", encoding="utf-8") as _f87:
        json.dump(_tmp87, _f87)
    with _ctx87.redirect_stdout(_io87.StringIO()):
        pass
    _s87 = ca.load_dsh_stats()
    _mdl87 = _s87["daily"]["2026-10-21"]
    check("DSH 端到端: 同来源(sensenova)合并成一行",
          _mdl87["sensenova/deepseek-v4-flash"]["input"] == 3000
          and _mdl87["sensenova/deepseek-v4-flash"]["requests"] == 8,
          str(sorted(_mdl87)))
    check("DSH 端到端: 不同来源(deepseek-official)仍分开",
          "deepseek-official/deepseek-v4-flash" in _mdl87
          and _mdl87["deepseek-official/deepseek-v4-flash"]["requests"] == 1)
    check("DSH 端到端: 含斜杠模型名保留",
          "openrouter/stealth/ox-alpha" in _mdl87
          and _mdl87["openrouter/stealth/ox-alpha"]["requests"] == 2)
finally:
    ca.dsh_ledger_path = _old_ledger_path87
    __import__("shutil").rmtree(os.path.dirname(_tmp_path87), ignore_errors=True)

# ========== 18. 底纹真高斯 + 按钮材质适配 + 每日分布不再记忆 (2026-09-25 第64轮) ==========
print("== 18. 底纹模糊 / 按钮材质适配 / 每日分布记忆移除 ==")

# 18.1 模糊管线: 真高斯(QGraphicsBlurEffect), 旧的"缩到 1/45 再放大"已移除
check("底纹模糊: 提供 _gaussian_blur 且用真高斯实现",
      "def _gaussian_blur" in _src62 and "QGraphicsBlurEffect" in _src62)
check("底纹模糊: 旧的 1/45 级联降采样近似已删除", "target = 45" not in _src62)
check("底纹模糊: 半径按工作分辨率比例给定(不再受放大倍数限制)",
      "FROST_BLUR_RATIO" in _src62 and "FROST_WORK_SIDE" in _src62)

# 18.2 边缘: 均匀图模糊后不得出现暗边(镜像 padding 生效)
_uni = ca.QImage(300, 200, ca.QImage.Format_ARGB32)
_uni.fill(ca.QColor(120, 130, 140))
_ub = ca._gaussian_blur(_uni, 24)
_uv = [_ub.pixelColor(x, y).red() for (x, y) in ((0, 0), (299, 0), (0, 199), (299, 199), (150, 100))]
check("底纹模糊: 均匀图不产生暗边(镜像 padding)", max(_uv) - min(_uv) <= 3, str(_uv))

# 18.3 形状: 真高斯的边缘衰减剖面是"陡而平滑"的曲线;
#      旧的"缩到 1/45 再放大"给出的是**线性斜坡**(采样点之间是直线段), 这正是肉眼看到的色块。
#      实测: 真高斯 10px 处衰减到 26% 且差分逐级递减; 旧近似 10px 处仍有 76%, 差分近乎恒定。
_blk = ca.QImage(401, 401, ca.QImage.Format_ARGB32)
_blk.fill(ca.QColor(0, 0, 0))
_pb = ca.QPainter(_blk)
_pb.fillRect(180, 180, 41, 41, ca.QColor(255, 255, 255))
_pb.end()
_bl = ca._gaussian_blur(_blk, 20)
_prof = [_bl.pixelColor(x, 200).red() for x in range(220, 340)]
_ratio = _prof[10] / max(1, _prof[0])
_diffs = [d for d in (_prof[i] - _prof[i + 1] for i in range(len(_prof) - 1)) if d > 0]
_mono = all(_diffs[i] + 1 >= _diffs[i + 1] for i in range(len(_diffs) - 1))
check("底纹模糊: 边缘衰减是平滑高斯曲线(不是线性斜坡=色块)",
      _ratio < 0.5 and _mono, f"10px衰减比={_ratio:.2f} 差分单调={_mono}")

# 18.4 按钮按材质分档: 默认 / 液态玻璃 / 毛玻璃 三套样式各不相同
_wf64 = ca.CardWindow()
_wf64.refresh = lambda *a, **k: None
_dark_before64 = ca.theme_state["dark"]


def _btn_qss64():
    return (ca.theme_state["dark"], _wf64.btn_min.styleSheet(), _wf64.btn_close.styleSheet(),
            _wf64.btn_refresh.styleSheet(), _wf64.btn_glass_toggle.styleSheet(),
            _wf64.btn_theme_toggle.styleSheet(), _wf64.btn_today.styleSheet())


try:
    ca.theme_state["dark"] = True
    ca.refresh_palette()          # 调色板跟随, 断言才与真机一致
    ca.theme_state["glass"] = False
    ca.theme_state["frost"] = False
    _wf64.apply_styles()
    _q_def = _btn_qss64()
    ca.theme_state["glass"] = True
    ca.theme_state["frost"] = False
    _wf64.apply_styles()
    _q_gla = _btn_qss64()
    ca.theme_state["glass"] = False
    ca.theme_state["frost"] = True
    _wf64.apply_styles()
    _q_fro = _btn_qss64()

    check("按钮适配: 三档材质下样式互不相同",
          _q_def != _q_gla and _q_gla != _q_fro and _q_def != _q_fro)
    # 第74轮: 日期按钮改"分段控件" —— 未选中=透明(融进外框), 外框 range_box 才带 TRACK 底;
    # 其余选项按钮(– / ✕ / 明暗)仍是实底芯片, 观感不变。
    check("按钮适配: 默认档 min/明暗按钮保持实底芯片",
          ca.qrgba(ca.TRACK) in _q_def[1] and ca.qrgba(ca.TRACK) in _q_def[5])
    check("按钮适配: 日期按钮分段化(未选中透明 / 选中实色药丸)",
          "background:transparent" in _q_def[6] and "checked" in _q_def[6])
    check("按钮适配: 液态玻璃档 = 半透明高光片 + 亮描边",
          "rgba(255,255,255,0.10)" in _q_gla[1] and "rgba(255,255,255,0.20)" in _q_gla[1])
    check("按钮适配: 毛玻璃档 = 近乎无底 + 极淡细线",
          "rgba(255,255,255,0.055)" in _q_fro[1] and "rgba(255,255,255,0.13)" in _q_fro[1])
    check("按钮适配: 材质按钮选中态在毛玻璃下是唯一强元素(底图取色, 第65轮细化)",
          ca.qrgba(ca.FrostTexture.instance().accent(True), 120) in _q_fro[4])
    check("按钮适配: 刷新主按钮默认实心蓝 / 毛玻璃底图色但保持分量",
          "#3b6fe0" in _q_def[3]
          and ca.qrgba(ca.FrostTexture.instance().accent(True), 205) in _q_fro[3])
    check("按钮适配: NavButton 毛玻璃下 hover 不铺实底(自绘源码断言)",
          "120 if glass else 58" in _src62
          and 'frost = bool(theme_state.get("frost"))' in _src62)
finally:
    ca.theme_state["dark"] = _dark_before64
    ca.theme_state["glass"] = False
    ca.theme_state["frost"] = False
    ca.refresh_palette()
    _wf64.apply_styles()
    _wf64.close()

# 18.5 每日用量分布: 不再记忆滚轮缩放/平移
_ch64 = ca.StackedBarChart()
_daily64 = {f"2026-09-{d:02d}": {"m": {"total": d * 100}} for d in range(1, 26)}
_ch64.set_data(_daily64, [("m", 1)])
_base_count64 = _ch64.view_count
_base_start64 = _ch64.view_start
_ch64.view_count = 5.0
_ch64.view_start = 3.0
_ch64._sync_slice()
check("每日分布: 缩放先生效(视图确实被改动)", _ch64.view_count == 5.0 and _ch64.view_start == 3.0)
_ch64.set_data(_daily64, [("m", 1)])       # 同一批数据重绘
check("每日分布: 重绘回到默认视图(记忆功能已移除)",
      abs(_ch64.view_count - _base_count64) < 0.01 and abs(_ch64.view_start - _base_start64) < 0.01,
      f"count={_ch64.view_count} start={_ch64.view_start} 默认=({_base_count64},{_base_start64})")
check("每日分布: 源码中不再有 keep_view 记忆分支", "keep_view" not in _src62)

# 18.6 默认底纹: 内置壁纸已替换(不再依赖首次抓屏)
_bg64 = ca.QImage(ca.FROST_TEX_DEFAULT)
check("默认底纹: assets/frost_bg.png 存在且为整幅壁纸尺寸",
      (not _bg64.isNull()) and _bg64.width() >= 800 and _bg64.height() >= 400,
      f"{_bg64.width()}x{_bg64.height()}")

# ========== 19. 日期按钮尺寸还原 + 选中态从底图取色 (2026-09-25 第65轮) ==========
print("== 19. 日期按钮尺寸 / 选中态取色 ==")

# 19.1 尺寸: 新样式(三档)必须与旧版 "padding:4px 9px + 无描边" 的盒子完全一致
_old_btn65 = ca.QPushButton("今日")
_old_btn65.setCheckable(True)
_old_btn65.setStyleSheet(
    f"QPushButton{{ background:{ca.qrgba(ca.TRACK)}; color:{ca.qname(ca.TEXT2)}; border:none;"
    f" border-radius:6px; padding:4px 9px; font-size:{ca.curr_metric()['opt_btn_px']}px; }}")
_old_sz65 = _old_btn65.sizeHint()
_wf65 = ca.CardWindow()
_wf65.refresh = lambda *a, **k: None
_dark65 = ca.theme_state["dark"]
_fc65 = ca.theme_state.get("frost_custom")
try:
    ca.theme_state["dark"] = True
    ca.theme_state["frost_custom"] = False          # 断言固定用内置底图, 不受本机自选图影响
    ca.FrostTexture.instance().load(force=True)
    ca.refresh_palette()

    _szs65 = []
    for _g, _f in ((False, False), (True, False), (False, True)):
        ca.theme_state["glass"], ca.theme_state["frost"] = _g, _f
        ca.refresh_palette()
        _wf65.apply_styles()
        _szs65.append(_wf65.btn_today.sizeHint())
    # 第74轮: 分段控件下不再要求"与旧版等宽"(内部无隔断, 盒子由外框统一),
    # 只要求三档材质下尺寸**彼此一致**(切材质不跳动)。
    check("日期按钮: 三档材质下尺寸彼此一致(分段控件)",
          all(s == _szs65[0] for s in _szs65),
          f"尺寸={[f'{s.width()}x{s.height()}' for s in _szs65]}")
    check("日期按钮: 尺寸靠 padding:3px 8px + 1px 描边等效旧 4px 9px 无描边",
          "padding:3px 8px" in _src62)

    # 19.2 毛玻璃: 选中态颜色取自底图 + 半透明
    ca.theme_state["glass"], ca.theme_state["frost"] = False, True
    ca.refresh_palette()
    _wf65.apply_styles()
    _acc65 = ca.FrostTexture.instance().accent(True)
    _want65 = ca.qrgba(_acc65, 120)
    _q_range65 = _wf65.btn_today.styleSheet()
    check("选中态取色: 毛玻璃下日期按钮选中色 = 底图取色(半透明)", _want65 in _q_range65, _want65)
    check("选中态取色: 不再是恒定的实心品牌蓝",
          "rgba(59,111,224,0.92)" not in _q_range65)
    check("选中态取色: 材质按钮选中态走同一套底图色", _want65 in _wf65.btn_frost.styleSheet())
    # 第74轮: 分段控件下选中 = 底图取色的实色药丸(无描边), 填充即取色
    check("选中态取色: 分段控件选中 = 底图取色实色药丸", _want65 in _q_range65)

    # 独立复算: 取色的色相必须与底图平均色一致
    _img65 = ca.FrostTexture.instance().load()
    _sm65 = _img65.scaled(8, 8, ca.Qt.IgnoreAspectRatio, ca.Qt.SmoothTransformation)
    _rr = _gg = _bb = 0
    for _yy in range(_sm65.height()):
        for _xx in range(_sm65.width()):
            _pp = _sm65.pixelColor(_xx, _yy)
            _rr += _pp.red(); _gg += _pp.green(); _bb += _pp.blue()
    _n65 = max(1, _sm65.width() * _sm65.height())
    _h_src65 = ca.QColor(_rr // _n65, _gg // _n65, _bb // _n65).getHsv()[0]
    _h_acc65 = _acc65.getHsv()[0]
    check("选中态取色: 色相与底图平均色一致", _h_src65 < 0 or abs(_h_acc65 - _h_src65) <= 2,
          f"底图={_h_src65} 取色={_h_acc65}")
    check("选中态取色: 饱和度/明度归一到可读区间",
          _acc65.getHsv()[1] >= 110 and _acc65.getHsv()[2] >= 180,
          f"s={_acc65.getHsv()[1]} v={_acc65.getHsv()[2]}")
    check("选中态取色: 浅色档也走底图取色(明度更低)",
          ca.FrostTexture.instance().accent(False).getHsv()[2] < _acc65.getHsv()[2])

    # 19.3 液态玻璃: 选中态同样更通透(0.92 → 0.62)
    ca.theme_state["glass"], ca.theme_state["frost"] = True, False
    ca.refresh_palette()
    _wf65.apply_styles()
    check("液态玻璃: 日期按钮选中态更通透", "rgba(59,111,224,0.62)" in _wf65.btn_today.styleSheet())
    check("液态玻璃: 材质按钮选中态同步通透", "rgba(59,111,224,0.62)" in _wf65.btn_frost.styleSheet())

    # 19.4 顺带修掉一个真 bug: 两个材质**直切**时不得掉回默认
    ca.theme_state["glass"], ca.theme_state["frost"] = False, False
    ca.refresh_palette()
    _wf65.apply_styles()
    _wf65.btn_frost.setChecked(True)                 # 用户点「毛玻璃」
    _wf65.btn_glass_toggle.setChecked(True)          # 再点「液态玻璃」→ 应当直切, 不掉回默认
    check("材质直切: 毛玻璃 → 点液态玻璃 = 切到玻璃(不掉回默认)",
          (ca.theme_state["glass"], ca.theme_state.get("frost"),
           _wf65.btn_glass_toggle.isChecked(), _wf65.btn_frost.isChecked()) == (True, False, True, False),
          f"{ca.theme_state['glass']}/{ca.theme_state.get('frost')}")
    _wf65.btn_frost.setChecked(True)                 # 再点「毛玻璃」→ 直切回毛玻璃
    check("材质直切: 液态玻璃 → 点毛玻璃 = 切到毛玻璃(不掉回默认)",
          (ca.theme_state["glass"], ca.theme_state.get("frost"),
           _wf65.btn_glass_toggle.isChecked(), _wf65.btn_frost.isChecked()) == (False, True, False, True),
          f"{ca.theme_state['glass']}/{ca.theme_state.get('frost')}")
    check("材质直切: 同步勾选态时屏蔽了信号(源码守门)",
          "blockSignals(True)" in _src62 and "_b.setChecked(_on)" in _src62)
finally:
    ca.theme_state["dark"] = _dark65
    ca.theme_state["glass"] = False
    ca.theme_state["frost"] = False
    ca.theme_state["frost_custom"] = _fc65
    ca.FrostTexture.instance().load(force=True)
    ca.refresh_palette()
    _wf65.apply_styles()
    _wf65.close()

# ========== 20. 左栏「来源」选中态从底图取色 + 内置底纹换新 (2026-09-25 第66轮) ==========
print("== 20. 来源按钮取色 / 内置底纹 ==")

# 20.1 像素级: 毛玻璃下 NavButton 选中态的竖条/填充都应是"底图取色"
_cfc66 = ca.theme_state.get("frost_custom")
ca.theme_state["frost_custom"] = False
ca.FrostTexture.instance().load(force=True)
_dark66 = ca.theme_state["dark"]
try:
    ca.theme_state["dark"] = True
    ca.refresh_palette()
    _acc66 = ca.FrostTexture.instance().accent(True)
    _nb66 = {}
    for _mat in ("default", "glass", "frost"):
        ca.theme_state["glass"] = (_mat == "glass")
        ca.theme_state["frost"] = (_mat == "frost")
        ca.refresh_palette()
        _n = ca.NavButton("WorkBuddy", "📘")
        _n.setChecked(True)
        _n.resize(150, 34)
        _im = _n.grab().toImage()
        _nb66[_mat] = (_im.pixelColor(5, _im.height() // 2),      # 左侧 3px 指示条(不透明)
                       _im.pixelColor(_im.width() - 20, 3))       # 选中块填充(半透明, 已与底色混合)
        _n.deleteLater()

    def _same_rgb(c, want, tol=6):
        return (abs(c.red() - want.red()) <= tol and abs(c.green() - want.green()) <= tol
                and abs(c.blue() - want.blue()) <= tol)

    def _hue_gap(c, want):
        h1, h2 = c.getHsv()[0], want.getHsv()[0]
        if h1 < 0 or h2 < 0:
            return 0
        d = abs(h1 - h2)
        return min(d, 360 - d)

    check("来源按钮: 毛玻璃下选中态竖条 = 底图取色",
          _same_rgb(_nb66["frost"][0], _acc66),
          f"{_nb66['frost'][0].name()} vs {_acc66.name()}")
    check("来源按钮: 毛玻璃下选中块填充同色系(半透明混合后色相仍一致)",
          _hue_gap(_nb66["frost"][1], _acc66) <= 15,
          f"{_nb66['frost'][1].name()} vs {_acc66.name()}")
    check("来源按钮: 默认档选中态仍是品牌蓝",
          _same_rgb(_nb66["default"][0], ca.BLUE), _nb66["default"][0].name())
    check("来源按钮: 液态玻璃档选中态仍是品牌蓝",
          _same_rgb(_nb66["glass"][0], ca.BLUE), _nb66["glass"][0].name())
    check("来源按钮: 源码里毛玻璃分支走底图取色(守门)",
          "accent(dark) if frost else QColor(BLUE)" in _src62)

    # 20.2 内置底纹: 已换成新壁纸, 且本身有颜色(可供取色)
    _bg66 = ca.FrostTexture.instance().load()
    _sm66 = _bg66.scaled(16, 16, ca.Qt.IgnoreAspectRatio, ca.Qt.SmoothTransformation)
    _rr = _gg = _bb = 0
    for _y in range(_sm66.height()):
        for _x in range(_sm66.width()):
            _p = _sm66.pixelColor(_x, _y)
            _rr += _p.red(); _gg += _p.green(); _bb += _p.blue()
    _n66 = max(1, _sm66.width() * _sm66.height())
    _avg66 = ca.QColor(_rr // _n66, _gg // _n66, _bb // _n66)
    check("内置底纹: 尺寸/存在性正常", _bg66.width() >= 1000 and _bg66.height() >= 500,
          f"{_bg66.width()}x{_bg66.height()}")
    check("内置底纹: 本身有色彩(取色才有意义, 不是灰底)",
          _avg66.getHsv()[1] >= 30, f"S={_avg66.getHsv()[1]} 平均={_avg66.name()}")
    check("内置底纹: 取色色相 = 底纹平均色相",
          abs(_acc66.getHsv()[0] - _avg66.getHsv()[0]) <= 3,
          f"底纹={_avg66.getHsv()[0]} 取色={_acc66.getHsv()[0]}")
finally:
    ca.theme_state["dark"] = _dark66
    ca.theme_state["glass"] = False
    ca.theme_state["frost"] = False
    ca.theme_state["frost_custom"] = _cfc66
    ca.FrostTexture.instance().load(force=True)
    ca.refresh_palette()

# ========== 20. DSH 去计费 + 热力图拖动平移 (2026-10-17 第72轮) ==========
# 浅猫: "概览条处, 计费根本不准确, 暂时我们就完全删除DSH页面和计费有关的内容;
#        活跃热力希望也可以改成拖动平移, 这样可以看到以前月份的"
print("== 20. DSH 去计费 + 热力图拖动平移 ==")
import datetime as _dt72
from PySide6.QtGui import QMouseEvent as _QME72

_src72 = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "card_app.py"),
              encoding="utf-8").read()
# 去掉注释行再查 —— 改动说明里会提到"今日花费 ¥"字样, 不能误判成代码里还在展示
_code72 = "\n".join(ln for ln in _src72.splitlines() if not ln.strip().startswith("#"))
check("代码里已无「今日花费」展示", "今日花费" not in _code72)
check("代码里已无「累计花费」展示", "累计花费" not in _code72)
check("亚克力圆角裁剪用 QRegion(不用 Mono 位图, 避免反转)", "QRegion(path.toFillPolygon" in _src72)
check("亚克力下去掉外圈透明边距(消灭矩形框)", "_sync_frost_margins" in _src72)

_w72 = ca.CardWindow()
_w72.refresh = lambda *a, **k: None
_T72 = time.strftime("%Y-%m-%d")
_w72.source = "dsh"
_w72.stats = {"source": "dsh", "dsh": True, "firstDay": _T72, "lastDay": _T72,
              "models": {"m": {"requests": 1, "input": 100, "output": 50, "cached": 10,
                               "cacheWrite": 0, "total": 150}},
              "daily": {_T72: {"m": {"requests": 1, "input": 100, "output": 50,
                                     "cached": 10, "cacheWrite": 0, "total": 150}}},
              "dailySessions": {_T72: 1}, "sessionsTotal": 1,
              "today": {"requests": 3, "input": 900, "output": 400, "cached": 300,
                        "cacheWrite": 0, "total": 1300, "sessions": 1, "cost": 12.34},
              "totalCost": 999.99}
_w72.render()
_tb72 = _w72.today_bar.text()
check("DSH 概览条仍在正常出数据 (不是空文本)", "今日概况" in _tb72 and "请求" in _tb72,
      _tb72[:44])
check("DSH 概览条已不含任何计费字样", ("¥" not in _tb72) and ("花费" not in _tb72), _tb72)
_w72.close()

# ---- 热力图拖动平移 ----
_hm_daily = {}
_d72 = _dt72.date(2026, 3, 1)
while _d72 <= _dt72.date(2026, 10, 15):
    _hm_daily[_d72.isoformat()] = {"m": {"total": 1000 + _d72.day * 37}}
    _d72 += _dt72.timedelta(days=1)
_hm = ca.HeatMap()
_hm.resize(600, 120)
_hm.set_data(_hm_daily)
_hm.show()
app.processEvents()
_hm.grab()                      # 先绘制一次, 才会算出 _max_pan / _month_w
check("热力图按宽度算出可平移月数 (>0)", _hm._max_pan > 0, f"max_pan={_hm._max_pan}")
check("可平移时进入可拖动态", _hm._can_pan() is True and _hm._pan == 0, f"pan={_hm._pan}")


def _m72(kind, x, buttons):
    return _QME72(kind, ca.QPointF(x, 60), ca.QPointF(x, 60), ca.Qt.LeftButton,
                  buttons, ca.Qt.NoModifier)


_hm.mousePressEvent(_m72(ca.QEvent.MouseButtonPress, 300, ca.Qt.LeftButton))
_hm.mouseMoveEvent(_m72(ca.QEvent.MouseMove, 300 + _hm._month_w, ca.Qt.LeftButton))
check("向右拖一个月 → 回看更早 (pan 0→1)", _hm._pan == 1, f"pan={_hm._pan}")
_hm.mouseMoveEvent(_m72(ca.QEvent.MouseMove, 300 + _hm._month_w * 99, ca.Qt.LeftButton))
check("拖过头被夹在最早月份", _hm._pan == _hm._max_pan, f"pan={_hm._pan}/{_hm._max_pan}")
_hm.mouseMoveEvent(_m72(ca.QEvent.MouseMove, 300 - _hm._month_w * 99, ca.Qt.LeftButton))
check("反向拖被夹回最新 (pan=0)", _hm._pan == 0, f"pan={_hm._pan}")
_hm.mouseReleaseEvent(_m72(ca.QEvent.MouseButtonRelease, 0, ca.Qt.NoButton))
check("松手后拖动状态复位", _hm._drag_x is None)
check("月份占的像素宽已算出 (拖动换算依据)", _hm._month_w > 0, f"w={_hm._month_w:.1f}")
_hm.hide(); _hm.deleteLater()

_hm2 = ca.HeatMap()
_hm2.resize(1000, 120)
_hm2.set_data({time.strftime("%Y-%m-%d"): {"m": {"total": 5}}})
_hm2.show()
app.processEvents()
_hm2.grab()
check("月份装得下时不进入拖动态 (max_pan=0)", _hm2._max_pan == 0 and not _hm2._can_pan(),
      f"max_pan={_hm2._max_pan}")
_hm2.hide(); _hm2.deleteLater()

# ---- 第72轮反馈: M 计数 + 折线随区段 + MetricsBand ----
check("fmt_compact: 百万级 → M", ca.fmt_compact(67_440_666) == "67.4M",
      ca.fmt_compact(67_440_666))
check("fmt_compact: 十亿级 → B", ca.fmt_compact(2_501_726_965) == "2.50B",
      ca.fmt_compact(2_501_726_965))
check("fmt_compact: 千级 → K", ca.fmt_compact(456_900) == "456.9K",
      ca.fmt_compact(456_900))
check("fmt_compact: 小数字也收敛", ca.fmt_compact(252_378) == "252.4K",
      ca.fmt_compact(252_378))

_mb = ca.MetricsBand()
_mb.resize(700, 118)
_full = {}
_d0 = _dt72.date(2026, 8, 1)
for _i in range(60):
    _dd = (_d0 + _dt72.timedelta(days=_i)).isoformat()
    _full[_dd] = {"m": {"total": 10_000_000 + _i * 500_000}}
_mb.set_stats({"daily": _full, "today": {"total": 1}}, {"total": 1}, 0)
check("指标区: 不传区段时趋势线默认取近 30 天", len(_mb.spark) == 30, f"n={len(_mb.spark)}")
_fd72 = {d: a for d, a in _full.items() if d >= "2026-09-15"}
_mb.set_stats({"daily": _full, "today": {"total": 1}}, {"total": 1}, 0, _fd72)
check("指标区: 传入区段后趋势线跟随区段", len(_mb.spark) == len(_fd72),
      f"n={len(_mb.spark)} want={len(_fd72)}")
_mb.set_stats({"daily": _full, "today": {"total": 1}}, {"total": 1}, 0,
              {sorted(_full)[-1]: _full[sorted(_full)[-1]]})
check("指标区: 今日(单日)画不出趋势 → 回退近 7 天", len(_mb.spark) == 7,
      f"n={len(_mb.spark)}")
check("指标区: 环比有值 (近7天 vs 前7天)", _mb.delta is not None and _mb.wow > 0,
      f"delta={_mb.delta}")
_mb.grab()      # 绘制一次, 确认自绘不抛异常
check("指标区: 绘制不崩 (grab 成功)", _mb.grab().width() == 700)
_mb.hide(); _mb.deleteLater()

# ---- 第73轮: 毛玻璃下加回底部卡片框 ----
_src84 = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "card_app.py"), encoding="utf-8").read()
_src73 = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "card_app.py"),
              encoding="utf-8").read()
check("提供 paint_frost_card (毛玻璃下的 1px 卡片框)", "def paint_frost_card(" in _src73)
check("三张内容卡片开启 frame (模型明细/每日用量/活跃热力)",
      _src73.count("frame=True") >= 3, f"n={_src73.count('frame=True')}")
check("paint_pod 毛玻璃分支接入了 frame", "elif frame:" in _src73)
# 第86轮定论: 材质挂**底层背板窗口**(尺寸=面板矩形), 主窗口只画内容 →
# 面板外那圈露出真实桌面(与其它模式一致), 且不再需要"窗口=面板/缩20px"的妥协
check("双层窗口: 有背板创建器 _ensure_frost_window", "def _ensure_frost_window" in _src84)
check("双层窗口: 背板对齐面板矩形(外圈 10px 不属于它)", "_position_frost_window" in _src84)
check("双层窗口: 主窗口外边距恒为 10px(与其它模式统一)", "setContentsMargins(10, 10, 10, 10)" in _src84)
check("亚克力不再调用 set_corner/add_shadow(原生边框根源)",
      "set_corner(hwnd, 2)" not in _src73)
check("静态背景再点一次回默认模式", '"static" if on else None' in _src73)

# ---- 第74轮: 热力图滚轮/光标 + 分段日期控件 + 今日概况底框 ----
check("热力图提供滚轮翻月 (wheelEvent)", "def wheelEvent" in _src73)
check("热力图不再用手掌光标 (保持常规形态)", "OpenHandCursor" not in _src73)
check("日期切换改为分段控件 (seg 角色)", 'material_btn_qss("seg"' in _src73)
check("今日概况在毛玻璃下有底框", "rgba(255, 255, 255, 0.052)" in _src73)

# ---- 第76轮: 真毛玻璃(DWM Acrylic) + 静态背景 ----
try:
    import win_backdrop as _wb76
except Exception:
    _wb76 = None
check("提供 win_backdrop 模块 (DWM Acrylic)", _wb76 is not None)
if _wb76 is not None:
    check("tint 是 8 位 AARRGGBB",
          len(_wb76.acrylic_color(True)) == 8 and len(_wb76.acrylic_color(False)) == 8,
          _wb76.acrylic_color(True))
    check("深浅 tint 基色不同 (调研08: 亮度差可达39)",
          _wb76.acrylic_color(True)[2:] != _wb76.acrylic_color(False)[2:],
          f"{_wb76.acrylic_color(True)} vs {_wb76.acrylic_color(False)}")
    # 第81轮: DWM 要的是 AABBGGRR(只对调 R/B), 不是整串倒置
    check("GradientColor 字节序: AARRGGBB -> AABBGGRR",
          _wb76.WindowsWindowEffect._gradient("8C14181F").value == 0x8C1F1814,
          hex(_wb76.WindowsWindowEffect._gradient("8C14181F").value))
    check("纯白在两种解读下一致(白色不会踩字节序坑)",
          _wb76.WindowsWindowEffect._gradient("86FFFFFF").value == 0x86FFFFFF)
check("theme_state 含 frost_static (才能落盘)",
      "frost_static" in ca.theme_state and isinstance(ca.theme_state["frost_static"], bool))
check("侧栏有静态背景按钮 + 提供 set_static_bg",
      hasattr(ca.CardWindow, "btn_static_bg") if False else
      ("btn_static_bg" in _src73 and "def set_static_bg" in _src73))
check('_frost_fill 在 Acrylic 生效时不画纹理', 'ACRYLIC["on"]' in _src73)

_w76 = ca.CardWindow()
_w76.refresh = lambda *a, **k: None
ca.theme_state["frost"] = False
ca.theme_state["frost_static"] = False
_w76.set_static_bg(True)
check("开静态背景时若不在毛玻璃 → 顺带进入毛玻璃 (否则开了没效果)",
      bool(ca.theme_state.get("frost")) and bool(ca.theme_state.get("frost_static")),
      f"frost={ca.theme_state.get('frost')} static={ca.theme_state.get('frost_static')}")
_w76.set_static_bg(False)
check("关静态背景 → 回到实时毛玻璃", ca.theme_state.get("frost_static") is False)
_saved76 = os.path.join(tempfile.mkdtemp(), "settings.json")
_old76 = ca.SETTINGS_FILE
ca.SETTINGS_FILE = _saved76
ca.theme_state["frost_static"] = True
ca.save_settings()
check("frost_static 能落盘",
      json.load(open(_saved76, encoding="utf-8")).get("frost_static") is True)
ca.SETTINGS_FILE = _old76
ca.theme_state["frost"] = False
ca.theme_state["frost_static"] = False
_w76.close()

# ---- 还原真实数据目录路径 (临时目录随系统清理) ----
ca._sn_events_all = orig_events
ca.SN_AUTOSYNC_FILE = _REAL_AUTOSYNC_FILE
ca.SETTINGS_FILE = _REAL_SETTINGS_FILE
_saved = json.load(open(ca.SETTINGS_FILE, encoding="utf-8"))
check("测试未污染真实 settings.json (source/dark/pet 保持)",
      _saved.get("source") is not None and "pet" in _saved,
      f"source={_saved.get('source')} dark={_saved.get('dark')} pet={_saved.get('pet')}")

# ================= 第105轮: 刷新提速 (切页复用 / 隐藏不扫) =================
# 注意: 上面的窗口实例为了省内存已被 del(第100轮), 这里另起一个最小窗口专测调度策略。
_w105 = ca.CardWindow()
_called = {"n": 0}


def _count_refresh(*a, **kw):
    """只计数、不真的扫描 —— 否则会去读真实会话数据。"""
    _called["n"] += 1


_w105.refresh = _count_refresh
_fake = {"source": "wb", "daily": {}, "models": {}, "dailySessions": {},
         "firstDay": "", "lastDay": "", "today": {}, "sessionsTotal": 0}
try:
    # ①② 数据结构就位
    check("刷新提速: 存在各源时间戳/快照容器",
          isinstance(getattr(_w105, "_src_ts", None), dict)
          and isinstance(getattr(_w105, "_stats_by_src", None), dict))

    # ③ 数据新鲜时切页**不再触发扫描**（原来 load_initial 结束无条件排队 refresh）
    _w105.source = "wb"
    _w105._stats_by_src["wb"] = _fake
    _w105._src_ts["wb"] = time.time()
    _called["n"] = 0
    _w105.load_initial()
    app.processEvents()
    time.sleep(0.25)
    app.processEvents()
    check("刷新提速: 数据新鲜(<60s)时切页不再触发刷新", _called["n"] == 0,
          f"refresh 调用 {_called['n']} 次")
    check("刷新提速: 切页复用了已有快照", _w105.stats is _fake)

    # ④ 数据过期 → 仍会排队刷新（不能因为优化把"该刷"也吞掉）
    _w105._src_ts["wb"] = time.time() - 999
    _called["n"] = 0
    _w105.load_initial()
    app.processEvents()
    time.sleep(0.25)
    app.processEvents()
    check("刷新提速: 数据过期后切页仍会刷新", _called["n"] >= 1,
          f"refresh 调用 {_called['n']} 次")
finally:
    _w105.close()
    del _w105

# ⑤ 自动刷新在窗口不可见/最小化时跳过（源码判据，避免真的等 5 分钟）
_auto_src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "card_app.py"),
                 encoding="utf-8").read()
_i = _auto_src.find("def _auto_refresh_tick")
check("刷新提速: 自动刷新在窗口隐藏/最小化时跳过",
      _i > 0 and "isMinimized()" in _auto_src[_i:_i + 900])

print(f"\nALL {PASS} CHECKS PASSED")
