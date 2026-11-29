# -*- coding: utf-8 -*-
"""
WorkBuddy 用量数据提取脚本
============================
数据来源（全部为 WorkBuddy 本机真实落盘数据）：
  1. ~/.workbuddy/projects/**/*.jsonl   —— 会话转录，含每次模型调用的 token 级用量
     providerData.usage    = {inputTokens, outputTokens, totalTokens,
                              inputTokensDetails:[{cached_tokens}],
                              outputTokensDetails:[{reasoning_tokens}]}
     providerData.rawUsage = {prompt_tokens, completion_tokens, total_tokens, credit, ...}
     rawUsage.credit 是「这一笔模型调用实际扣的积分」，逐笔累加即该轮积分。
  2. ~/.workbuddy/workbuddy.db 的 session_usage / sessions 表
     session_usage.credit_json = {conversationRequestId: 积分}  —— 积分账本
     sessions                  = 会话标题 / 项目路径 / 模型 / 模式

积分口径：账本优先，账本完全没有的轮次才用转录逐笔积分补上（字段
creditFromTranscript），绝不反过来覆盖账本。2026-11-15 起不再扫运行日志。

输出：usage-data.js  （挂到 window.WB_USAGE，供 index.html 直接 <script> 加载，
     避免 file:// 下的 fetch 跨域限制）
"""
import json
import glob
import os
import re
import sys
import time
import sqlite3
import collections
import urllib.parse
from datetime import datetime


def write_atomic(path, text, retries=6):
    """原子写：先写同目录的 .tmp，再 os.replace 换名。

    直接 open(path, "w") 是「先截断再写」—— 页面恰好在这几百毫秒里 reload，
    会读到半截 JS（`window.WB_USAGE = {"records":[`）并当成语法错误，整个看板
    白屏。os.replace 在同一分区是原子的：读者要么拿到旧文件，要么拿到完整的
    新文件，不存在中间态。

    Windows 上被杀软 / 搜索索引短暂占用时 replace 会抛 PermissionError，退避
    重试几次，别把一次瞬时占用变成整轮采集失败。
    """
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
    except BaseException:
        try:
            os.unlink(tmp)          # 自己都没写完，别留垃圾
        except OSError:
            pass
        raise

    for i in range(retries):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            # Windows：目标正被读者打开（浏览器 / server.py 正在读这个文件）。
            # CPython 的 open 不带 FILE_SHARE_DELETE，此刻换名会被拒；读者读完
            # 就会放开，退避等一下即可。
            if i == retries - 1:
                break
            time.sleep(0.1 * (i + 1))
        except OSError:
            break

    # 重试用尽还是换不了名（被长期占用 / 权限异常）。宁可直接覆盖写把手上的数据
    # 落下去，也不要整轮采集失败 —— 最坏只是退回改造前的行为（理论上仍可能被读
    # 到半截），但不会让看板只剩 stale 数据。
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    try:
        os.unlink(tmp)
    except OSError:
        pass

HOME = os.path.expanduser("~")
WB = os.path.join(HOME, ".workbuddy")
PROJ_GLOB = os.path.join(WB, "projects", "**", "*.jsonl")
DB = os.path.join(WB, "workbuddy.db")
# 产物写到哪：默认与脚本同目录。打包成 exe 后 __file__ 落在 PyInstaller 的临时解包目录，
# 直接写会写进临时目录、进程一退就没了 —— 所以由启动器用 WB_DATA_DIR 指回 exe 所在目录。
OUT = os.path.join(os.environ.get("WB_DATA_DIR") or os.path.dirname(os.path.abspath(__file__)),
                   "usage-data.js")

# ---------------------------------------------------------------- 工具函数
def ts_to_dt(ts):
    """毫秒时间戳 -> datetime"""
    return datetime.fromtimestamp(ts / 1000.0) if isinstance(ts, (int, float)) else None


def norm_model(raw, request_model_name):
    """把各种模型别名归一到可读名称"""
    m = (raw or request_model_name or "").strip()
    alias = {
        "fast-model": "快速模型",
        "快速": "快速模型",
        "auto": "自动选择",
        "": "未标注",
    }
    key = m.lower()
    if key in alias:
        return alias[key]
    # 统一 deepseek 系列大小写
    pretty = {
        "deepseek-v4-flash": "DeepSeek-V4-Flash",
        "deepseek-v4-pro": "DeepSeek-V4-Pro",
        "deepseek-v4.1-flash": "DeepSeek-V4.1-Flash",
        "hy4-preview": "Hunyuan4-Preview",
        "glm-5.3": "GLM-5.3",
        "glm-5.3-flash": "GLM-5.3-Flash",
        "kimi-k2.6": "Kimi-K2.6",
        "kimi-k2.7": "Kimi-K2.7",
        "space-bunny": "Space-Bunny",
    }
    return pretty.get(key, m)


def proj_label(cwd):
    """把项目路径转成可读标签。

    优先级：定时任务/Claw 这类特殊目录 -> 工作区里实际的工程目录名 -> 时间戳
    WorkBuddy 的会话目录多为 2026-09-21-14-29-57 这种时间戳名，直接当项目名可读性差，
    所以往工作区里看一眼有没有真实工程目录（anime-tracker / wb-usage-dashboard 等），
    有就拿它当项目名 —— 那才是"这是什么项目"的答案。
    """
    if not cwd:
        return "未知项目"
    c = cwd.replace("\\", "/").rstrip("/")
    if "automation-" in c:
        return "定时任务 · 睡前天气推送"
    if c.endswith("/Claw"):
        return "Claw 主会话"
    tail = c.split("/")[-1]

    # 时间戳式工作区：找找里面真正的工程目录
    if re.match(r"^\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}$", tail):
        try:
            subs = sorted(
                x for x in os.listdir(cwd)
                if os.path.isdir(os.path.join(cwd, x))
                and not x.startswith(".")
                and ".bak_" not in x
                and not x.startswith("_")
            )
        except Exception:
            subs = []
        if subs:
            # 多个工程时取第一个，并标注数量，避免名字掩盖别的项目
            name = subs[0]
            return name if len(subs) == 1 else f"{name} 等 {len(subs)} 个"
        # 没有工程目录，退回「月/日 时:分」
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})-(\d{2})-(\d{2})-\d{2}$", tail)
        return f"{m.group(2)}/{m.group(3)} {m.group(4)}:{m.group(5)}"
    return tail or "未知项目"


# 平台注入的外壳标签，这些不是用户真正问的话
_INJECT_TAGS = ("system-reminder", "conversation_history_summary",
                "user_info", "additional_data", "project_context",
                "memory_and_skills_reminder", "product_identity")


def clean_prompt(text):
    """从一条 user 消息里剥出用户真正问的那句话。

    WorkBuddy 的 user 消息常被平台外壳包裹（<system-reminder> 环境信息、
    <conversation_history_summary> 摘要回灌等），直接拿 text 会得到
    "IDE Theme: light..." 这种噪声，必须剥掉。返回 "" 表示这条不是真提问。
    """
    if not text or not isinstance(text, str):
        return ""
    t = text
    # 逐个剥掉平台注入块（成对出现）
    for tag in _INJECT_TAGS:
        t = re.sub(r"<%s[^>]*>.*?</%s>" % (tag, tag), "", t, flags=re.S)
    # 平台外壳有时只开不闭，兜底砍掉残留的开标签及其内容
    t = re.sub(r"<(%s)[^>]*>.*$" % "|".join(_INJECT_TAGS), "", t, flags=re.S)
    # 剥掉 <user_query> 外壳但保留里面的正文
    m = re.search(r"<user_query>(.*?)</user_query>", t, flags=re.S)
    if m:
        t = m.group(1)
    else:
        t = re.sub(r"</?user_query>", "", t)
    t = re.sub(r"<[a-z_][a-z0-9_-]*>.*?</[a-z_][a-z0-9_-]*>", "", t, flags=re.S)
    t = re.sub(r"\s+", " ", t).strip()
    # 摘要/续跑这类机器话，不算用户提问
    if t.startswith("Please continue with the conversation"):
        return ""
    if t.startswith("<"):
        return ""
    return t


def clip_title(s, limit=42):
    """把提问首句压成标题：去换行、超长截断加省略号"""
    s = re.sub(r"\s+", " ", (s or "")).strip()
    s = re.sub(r"^(请|帮我|你|麻烦|我想要?|我想|能不能|可以|能不能帮)[，,、\s]*", "", s)
    if len(s) <= limit:
        return s
    return s[:limit].rstrip() + "…"


# Ardot 画布给会话打的分组头，形如 @scene#33:"移动端App"，不是人话
_SCENE_RE = re.compile(r'^@scene#\d+:(?:"([^"]*)"\s*)?')


def clean_title(t):
    """规范化会话标题：剥掉平台分组头、压缩空白。

    Ardot 场景会把标题写成 @scene#33:"移动端App" 参考小红书的设计风格，帮我设计…
    前面的 @scene#33: 对人是噪声，后面那句才是真正想干的事。
    """
    s = re.sub(r"\s+", " ", (t or "")).strip()
    m = _SCENE_RE.match(s)
    if m:
        scene, rest = m.group(1), s[m.end():].strip()
        if rest:
            # 有正文就用正文，场景名降级为前缀提示
            s = rest if not scene else f"{rest}"
        elif scene:
            s = scene
    return s


def is_subagent(sid):
    """子代理（subagent）会话：由主会话临时派生，不该当成独立会话列出来。

    识别方式：其转录位于 <父会话>/subagents/agent-<hash>.jsonl，
    sessionId 形如 agent-31103437；但实际用量常以父会话 id 记账（见下），
    所以这里服务于「给这类记录换个可读名字」。
    """
    return bool(sid and re.match(r"^agent-[0-9a-f]{6,}$", sid))


# ---------------------------------------------------------------- 1. 读数据库
sess_meta = {}
credit = {}          # conversationRequestId -> 积分
ctx_used = {}        # sessionId -> 上下文占用 token
ctx_size = {}        # sessionId -> 上下文窗口大小

def open_ledger_readonly(db_path, timeout=5.0):
    """以只读方式打开积分账本库；打不开才退回旧的读写方式。

    这个库是 WorkBuddy 桌面端自己的（它正在往里写），我们只是路过的客人：
    `mode=ro` 保证任何情况下都改不动它的账，也不会在我们手里做 checkpoint。

    实测（SQLite 3.x / WAL 库）两条注意：
    1. 只读连接仍会在库旁边留下 `-shm`（32KB）和 0 字节的 `-wal` —— 它没有写权限
       去做 checkpoint 回收，所以关连接时删不掉。客户端下次启动会正常复用它，
       不用管；**更不要去替它删**，客户端正跑时那是它的锁表和 WAL 索引，删了就炸。
    2. 只读打不开的情形确实存在（有热日志要回滚、目录权限特殊、旧版本 SQLite
       在 WAL 下必须有可写 `-shm`）。所以失败时**降级为普通读写打开**：
       少一层自动保护可以接受，打不开库让看板空一片不可接受。
    """
    abs_path = os.path.abspath(db_path).replace("\\", "/")
    uri = "file:%s?mode=ro" % urllib.parse.quote(abs_path, safe="/:")
    try:
        return sqlite3.connect(uri, uri=True, timeout=timeout)
    except sqlite3.Error as e:
        print("  ! 账本只读打开失败（%s），退回读写模式" % e, file=sys.stderr)
        return sqlite3.connect(db_path, timeout=timeout)


if os.path.exists(DB):
    con = open_ledger_readonly(DB)
    try:
        con.row_factory = sqlite3.Row
        for r in con.execute(
            "select id,cwd,title,custom_title,created_at,last_activity_at,"
            "model,source_mode,mode,is_playground,is_background_automation from sessions"
        ):
            d = dict(r)
            sess_meta[d["id"]] = {
                "title": d["custom_title"] or d["title"] or "未命名会话",
                "cwd": d["cwd"] or "",
                "project": proj_label(d["cwd"]),
                "created_at": d["created_at"],
                "last_activity_at": d["last_activity_at"] or d["created_at"],
                "model": d["model"],
                "mode": d["mode"] or d["source_mode"] or "craft",
                "kind": (
                    "定时任务" if d["is_background_automation"]
                    else ("临时会话" if d["is_playground"] else "常规会话")
                ),
            }
        for sid, used, size, cj in con.execute(
            "select session_id, used, size, credit_json from session_usage"
        ):
            ctx_used[sid] = used
            ctx_size[sid] = size
            if cj:
                try:
                    for k, v in json.loads(cj).items():
                        credit[k] = credit.get(k, 0.0) + float(v)
                except Exception:
                    pass
    finally:
        con.close()

# --------------------------------------- 1b. 积分兜底源：会话转录（旧日志法已退休）
# 旧做法：扫 ~/.workbuddy/logs/**/*.log 里的
#   [SessionManager][credit] Credit received: rootRequestId=..., credit=1.23
# 2026-11-15 实测已完全失效：客户端定期清理历史日志，现存日志只剩
# source=response_done / credit=undefined 的重复行（脚本本来就要跳过它们防重复计数），
# 这一级兜底实际补回 0 轮 0 分；看板因此有 317 轮显示 0 分、少算 1336.65 分。
#
# 现在改从会话转录的 providerData.rawUsage.credit 取「逐次调用积分」，
# 在第 2 段扫 JSONL 时按 requestId 累加（字段 creditTranscript）。
# 口径不变：账本优先，转录只补「账本完全没有」的轮次，绝不覆盖账本。

# ------------------------------------------------- 2. 读会话转录，逐次调用汇总
# 同一 conversationRequestId 下会有多次模型调用（工具循环），
# 这里按 requestId 聚合为一条“轮次”；若缺失则退化为 (sessionId, 分钟) 归组。
groups = collections.defaultdict(lambda: {
    "inputTokens": 0, "outputTokens": 0, "totalTokens": 0,
    "cachedTokens": 0, "reasoningTokens": 0, "calls": 0,
    "creditTranscript": 0.0,   # 该轮所有模型调用的 rawUsage.credit 之和
    "ts": None, "sessionId": None, "model": None, "requestId": None,
})

# 转录兜底：sessions 表是靠不住的 —— 会话被删、或被平台停止登记之后，
# 只有转录里还留着「第一句提问」和「cwd」。用它们兜住标题和项目名。
tr_title = {}        # sessionId -> 第一句真实提问（最早时间戳优先）
tr_title_ts = {}     # sessionId -> 该提问的时间戳
tr_cwd = {}          # sessionId -> 转录里记录的 cwd
tr_usage = {}        # sessionId -> 是否出现过模型用量（过滤掉无消耗的空转录）
tr_sub = {}          # sessionId -> 父会话 id（转录位于 <父>/subagents/ 时）

for path in glob.glob(PROJ_GLOB, recursive=True):
    # 句柄交给 with：原来 open() 之后靠循环末尾 fh.close() 收尾，
    # 循环体里抛一次异常就轮不到它执行 —— 眼下 CPython 靠引用计数还能在帧销毁时
    # 顺手关掉，但那是「运气」，非 CPython 实现和日后把这段挪进函数都会变成真泄漏。
    # 改成 with 后关闭与作用域绑定，不看 GC 脸色。
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue

                ts = d.get("timestamp")
                sid = d.get("sessionId") or "unknown"

                # ---- 标记：这条转录来自某个主会话派生的子代理目录，名字该带上父会话
                if "/subagents/" in path.replace("\\", "/") and sid not in tr_sub:
                    parent = os.path.basename(os.path.dirname(os.path.dirname(path.replace("\\", "/"))))
                    tr_sub[sid] = parent

                # ---- 兜底素材 1：cwd（转录里每行都可能带，取到就用）
                cwd = d.get("cwd")
                if cwd and sid not in tr_cwd:
                    tr_cwd[sid] = cwd

                # ---- 兜底素材 2：第一句真实提问（只认标了 role=user 的 message）
                # 只取最早 timestamp 的那条，避免被后续追问覆盖
                if d.get("type") == "message" and d.get("role") == "user" and sid not in tr_title:
                    parts = d.get("content")
                    if isinstance(parts, list):
                        for c in parts:
                            if not isinstance(c, dict):
                                continue
                            q = clean_prompt(c.get("text"))
                            if q:
                                tr_title[sid] = q
                                tr_title_ts[sid] = ts or 0
                                break

                pd = d.get("providerData") or {}
                u = pd.get("usage")
                if not u:
                    continue

                tr_usage[sid] = True
                rid = pd.get("conversationRequestId") or pd.get("traceId")
                if not rid:
                    dt = ts_to_dt(ts)
                    rid = "%s|%s" % (sid, dt.strftime("%Y%m%d%H%M") if dt else "na")

                g = groups[rid]
                g["requestId"] = rid
                g["sessionId"] = sid
                g["model"] = norm_model(pd.get("model"), pd.get("requestModelName"))
                if ts and (g["ts"] is None or ts < g["ts"]):
                    g["ts"] = ts

                # 逐次调用积分：rawUsage.credit 是服务端这一笔模型调用实际扣的分。
                # 同一轮里工具循环会调用模型多次，累加起来才是这一轮的积分。
                # 老版本（9 月 hy3/hy4-preview）这个字段全为 0，保持 0 即可。
                ru = pd.get("rawUsage") or {}
                c = ru.get("credit") if isinstance(ru, dict) else None
                if isinstance(c, (int, float)) and c > 0:
                    g["creditTranscript"] += float(c)

                itd = u.get("inputTokensDetails") or [{}]
                otd = u.get("outputTokensDetails") or [{}]
                g["inputTokens"] += u.get("inputTokens") or 0
                g["outputTokens"] += u.get("outputTokens") or 0
                g["totalTokens"] += u.get("totalTokens") or 0
                g["cachedTokens"] += itd[0].get("cached_tokens", 0) or 0
                g["reasoningTokens"] += otd[0].get("reasoning_tokens", 0) or 0
                g["calls"] += 1
    except OSError:
        # 扫的途中文件被客户端删/改名（会话被清理）很常见，跳过即可
        continue

# ---------------------------------------------------------------- 3. 逐条展开
records = []
for rid, g in groups.items():
    dt = ts_to_dt(g["ts"])
    if dt is None:
        continue
    sid = g["sessionId"]
    meta = sess_meta.get(sid, {})
    inp = g["inputTokens"]
    cached = g["cachedTokens"]

    # 标题三级兜底：sessions 表的标题 -> 转录里的第一句提问 -> 占位
    # 会话被删、或平台停止登记新会话时，前两级会依次失效
    guess = False
    title = clean_title(meta.get("title"))
    if not title:
        if sid in tr_sub:
            # 子代理会话：标成「子代理 · <父会话名>」，比甩一句原始提问可读
            pname = clean_title(sess_meta.get(tr_sub[sid], {}).get("title")) or "主会话"
            title = "子代理 · " + pname
        else:
            title = clip_title(tr_title.get(sid, ""))
        if not title:
            title = "未命名会话"
        guess = True

    # 项目名两级兜底：sessions 表的 cwd -> 转录里的 cwd -> 占位
    project = meta.get("project")
    if not project:
        project = proj_label(tr_cwd.get(sid, ""))

    # 积分两级来源：官方账本 -> 会话转录逐笔兜底 -> 未计费
    # 转录只在账本完全没有这一轮时启用，绝不覆盖账本。
    # 2026-11-15 实测：账本 905 轮；转录另覆盖 486 轮，其中 317 轮确实扣了分。
    cr = credit.get(rid)
    from_transcript = False
    if cr is None and g["creditTranscript"] > 0:
        cr = g["creditTranscript"]
        from_transcript = True

    records.append({
        "ts": int(g["ts"]),
        "time": dt.strftime("%Y-%m-%d %H:%M:%S"),
        "date": dt.strftime("%Y-%m-%d"),
        "hour": dt.hour,
        "sessionId": sid,
        "session": title,
        "project": project,
        "kind": meta.get("kind", "常规会话"),
        "mode": meta.get("mode", "craft"),
        "model": g["model"],
        "calls": g["calls"],
        "inputTokens": inp,
        "outputTokens": g["outputTokens"],
        "totalTokens": g["totalTokens"],
        "cachedTokens": cached,
        # 缓存命中率 = 命中缓存的输入 token / 总输入 token
        "cacheHitRate": (cached / inp) if inp else 0.0,
        "reasoningTokens": g["reasoningTokens"],
        "credit": round(cr or 0.0, 4),
        "hasCredit": rid in credit,
        # 积分是否取自会话转录（平台没写本地账本）——看板据此标注来源
        "creditFromTranscript": from_transcript,
        "contextUsed": ctx_used.get(sid),
        "contextSize": ctx_size.get(sid),
        # 标题/项目名是否为转录兜底得来的（看板据此弱化显示，提醒是推断值）
        "titleGuess": guess,
    })

records.sort(key=lambda r: r["ts"])

# ---------------------------------------------------------------- 4. 统计输出
if records:
    d0 = min(r["date"] for r in records)
    d1 = max(r["date"] for r in records)
else:
    d0 = d1 = datetime.now().strftime("%Y-%m-%d")

total_credit = round(sum(r["credit"] for r in records), 2)
total_input = sum(r["inputTokens"] for r in records)
total_output = sum(r["outputTokens"] for r in records)
total_tokens = sum(r["totalTokens"] for r in records)
total_cached = sum(r["cachedTokens"] for r in records)
total_reasoning = sum(r["reasoningTokens"] for r in records)

payload = {
    "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    "range": {"start": d0, "end": d1},
    "records": records,
    "summary": {
        "requests": len(records),
        "sessions": len({r["sessionId"] for r in records}),
        "credit": total_credit,
        "inputTokens": total_input,
        "outputTokens": total_output,
        "totalTokens": total_tokens,
        "cachedTokens": total_cached,
        "reasoningTokens": total_reasoning,
        "cacheHitRate": (total_cached / total_input) if total_input else 0.0,
        "models": len({r["model"] for r in records}),
        "projects": len({r["project"] for r in records}),
    },
}

write_atomic(OUT, "// 由 workbuddy_fetch.py 自动生成，数据来自本机 WorkBuddy 真实使用记录\n"
                  "window.WB_USAGE = " +
                  json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + ";\n")

print("已生成:", OUT)
print("记录数: %d | 会话数: %d | 积分: %s" % (len(records), payload["summary"]["sessions"], total_credit))
print("Token: 输入 %s / 输出 %s / 合计 %s" % (f"{total_input:,}", f"{total_output:,}", f"{total_tokens:,}"))
print("缓存命中率: %.2f%%" % (payload["summary"]["cacheHitRate"] * 100))
print("时间范围: %s ~ %s" % (d0, d1))
print("模型: %s" % ", ".join(sorted({r["model"] for r in records})))

# 标题兜底情况：sessions 表靠不住时，这些数量会明显大于 0
_guess = {}
for r in records:
    if r.get("titleGuess"):
        _guess[r["sessionId"]] = r["session"]
if _guess:
    print("标题兜底: %d 个会话的标题取自转录（未登记在 sessions 表）" % len(_guess))
    for _sid, _nm in sorted(_guess.items(), key=lambda x: x[1]):
        print("   - %s" % _nm)

# 积分兜底情况：账本漏记的轮次有多少、从会话转录补回多少分
_dash = [r for r in records if r["creditFromTranscript"]]
if _dash:
    _ledger_sum = sum(r["credit"] for r in records if r["hasCredit"])
    _tr_sum = sum(r["credit"] for r in _dash)
    _by_sess = collections.defaultdict(lambda: [0, 0.0])
    for r in _dash:
        _by_sess[r["session"]][0] += 1
        _by_sess[r["session"]][1] += r["credit"]
    print("积分兜底: %d 轮账本漏记、从会话转录补回 %s 积分"
          % (len(_dash), round(_tr_sum, 2)))
    print("          账本自身记录 %.2f 分，合并后总计 %.2f 分"
          % (_ledger_sum, total_credit))
    for _nm, (_n, _v) in sorted(_by_sess.items(), key=lambda x: -x[1][1])[:8]:
        print("   - %-34s %2d 轮  %s 分" % (_nm[:34], _n, round(_v, 2)))
