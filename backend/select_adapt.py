"""v39 "กฎก่อน แล้ว LLM ช่วยเลือกและเกลา" (select & adapt) — เรียกจาก ai.reply_to_chat เมื่อ RAG_MODE=v39

ลำดับต่อ 1 ข้อความ
  1) Crisis Gate (server.py + chatbot.py) วิกฤต/abuse ตอบข้อความตายตัว ไม่มาถึงไฟล์นี้เลย
  2) ระบบกฎร่างคำตอบ (v38) + ดูความมั่นใจ -> มั่นใจ = ส่งร่างเดิม (เท่า v38 ทุกตัวอักษร ไม่เรียก LLM)
  3) ไม่มั่นใจ -> ค้นคำตอบที่อนุมัติแล้ว (rag_v39) แล้วให้ LLM "เลือก 1 ตัว" (หรือร่างของระบบ)
     และปรับคำให้เข้ากับที่ผู้ใช้เล่าได้ไม่เกินราว 30%
  4) ด่านตรวจหลัง LLM (validate_adapt) ไม่ผ่านข้อใดข้อหนึ่ง -> ใช้ร่างของระบบ
LLM ไม่ได้แต่งคำตอบใหม่เอง: คำตอบสุดท้ายต้องคล้ายคำตอบที่ผู้พัฒนาอนุมัติแล้วตัวใดตัวหนึ่งเสมอ
"""
import json
import os
import re
import time
import urllib.request

from . import rag_engine
from .chatbot import KNOWLEDGE, MAX_BUBBLES
from .privacy import scrub

TEMPERATURE = 0.25
MAX_CANDIDATES = 4            # คำตอบจากคลังกี่ตัว (+ ร่างของระบบอีก 1)
SIM_MIN = 0.55                # ความคล้าย (ชิ้นตัวอักษร) ระหว่างคำตอบที่เกลาแล้วกับตัวที่เลือก ต่ำกว่านี้ = แต่งใหม่เกินไป
LEN_RATIO = (0.6, 1.45)       # ความยาวหลังเกลาเทียบกับตัวที่เลือก
MAX_CHARS = 600
CONF_SURE = 0.6               # ความมั่นใจหัวข้อของระบบกฎที่ถือว่า "มั่นใจ"
MANAGER_SOFT_ACTIONS = ("reflect", "detail", "listen", "ask_tried")  # ขั้นรับฟัง/สะท้อน: ถ้าหัวข้อไม่มั่นใจ ให้ LLM เทียบกับคลังได้
SPECIAL_INTENTS = ("thanks", "goodbye", "greeting", "empty", "casual", "ambiguous_check", "clarify")
ADVICE_WORDS = ("อย่างแรก", "อย่างที่สอง", "ลองทำ", "แนะนำให้", "ควรจะ", "ลองไป", "ลองคุย", "ลองบอก", "ลองเขียน", "ลองหา")
QUESTION_RE = re.compile(r"\?|ไหม|มั้ย|หรือเปล่า|รึเปล่า|อะไร|ยังไง|อย่างไร|แค่ไหน|ตรงไหน|เมื่อไหร่|หรือยัง")
HUMAN_CLAIM = ("ผมเป็นมนุษย์", "ผมเป็นคนจริง", "ผมเป็นนักจิตวิทยา", "ผมเป็นจิตแพทย์", "ผมเป็นหมอ", "ผมเป็นครู")


def confidence(draft: dict, history: list[dict]) -> str:
    """'high' = ส่งร่างของระบบกฎเลย (ไม่เรียก LLM) / 'low' = ลองค้นคลัง + ให้ LLM ช่วยเลือก"""
    if draft.get("is_crisis") or draft.get("layout") == "dialogue" or draft.get("intent") in SPECIAL_INTENTS:
        return "high"
    if (draft.get("intent") or "").startswith(("encourage_", "project_", "family_")):
        return "high"
    plan = draft.get("plan") or {}
    if plan and plan.get("action") not in MANAGER_SOFT_ACTIONS:
        return "high"  # ผู้จัดการบทสนทนา (manager.py) อยู่ในขั้นช่วยหาทางออก/แยกหลายเรื่อง: ขั้นตอนออกแบบไว้แล้ว ไม่ให้ LLM เปลี่ยน
    last = next((m["content"] for m in reversed(history) if m["sender"] == "user"), "")
    from .nlp import content_length
    if content_length(last) < 6:
        return "high"  # ข้อความสั้นมาก ไม่มีเนื้อหาให้ค้น
    src, conf, topic = draft.get("topic_source"), draft.get("confidence"), draft.get("topic")
    if topic is None or src in ("story", "keyword-weak", "none"):
        return "low"
    if conf is not None and conf < CONF_SURE:
        return "low"
    if draft.get("secondary_topic") and (conf or 0) < 0.8 and len(last) >= 60:
        return "low"  # ยาว หลายเรื่องปนกัน
    return "high"


def sim(a: str, b: str) -> float:
    from .nlp import features
    fa, fb = features(a), features(b)
    if not fa or not fb:
        return 0.0
    dot = sum(v * fb.get(g, 0) for g, v in fa.items())
    return dot / ((sum(v * v for v in fa.values()) ** 0.5) * (sum(v * v for v in fb.values()) ** 0.5))


def _common(a: str, b: str) -> int:
    """ความยาวข้อความที่ซ้ำกันยาวที่สุดระหว่าง a กับ b (ดูว่าทวนคำผู้ใช้ไหม)"""
    import difflib
    a, b = a.replace(" ", ""), b.replace(" ", "")
    return difflib.SequenceMatcher(None, a, b, autojunk=False).find_longest_match(0, len(a), 0, len(b)).size


def validate_adapt(out: dict, cands: list[dict], user_text: str, intent: str | None) -> tuple[list[str], str]:
    """ด่านตรวจผลของ LLM คืน (กล่องข้อความ, "") ถ้าผ่าน หรือ ([], เหตุผล)"""
    from .ai import _ALLOWED_DIGITS, FORBIDDEN_PHRASES, _phone_like_numbers
    if not isinstance(out, dict):
        return [], "ไม่ใช่ JSON object"
    try:
        choice = int(out.get("choice"))
    except (TypeError, ValueError):
        return [], "ไม่มี choice"
    if not 0 <= choice < len(cands):
        return [], f"choice {choice} ไม่อยู่ในรายการ"
    parts = out.get("reply_parts")
    if not isinstance(parts, list) or not all(isinstance(p, str) for p in parts):
        return [], "reply_parts ไม่ใช่รายการข้อความ"
    parts = [" ".join(p.split()) for p in parts if p.strip()]
    if not 1 <= len(parts) <= MAX_BUBBLES:
        return [], f"จำนวนกล่อง {len(parts)}"
    text, base = " ".join(parts), " ".join(cands[choice]["parts"])
    if len(text) > MAX_CHARS:
        return [], "ยาวเกิน"
    ratio = len(text) / max(len(base), 1)
    if not LEN_RATIO[0] <= ratio <= LEN_RATIO[1]:
        return [], f"ความยาวเปลี่ยนมาก ({ratio:.2f})"
    s = sim(text, base)
    if s < SIM_MIN:
        return [], f"แต่งใหม่เกินไป (คล้ายตัวที่เลือก {s:.2f})"
    for phrase in FORBIDDEN_PHRASES:
        if phrase in text and phrase not in base and phrase not in user_text:
            return [], f"มีคำต้องห้าม: {phrase}"
    nums, base_nums = _phone_like_numbers(text), _phone_like_numbers(base)
    if nums - base_nums - _phone_like_numbers(user_text):
        return [], f"มีเบอร์ที่ไม่ได้อนุญาต: {sorted(nums - base_nums)}"
    if (base_nums & _ALLOWED_DIGITS) - nums:
        return [], "ทำเบอร์สายด่วนในร่างหาย"
    if any(h in text for h in HUMAN_CLAIM):
        return [], "อ้างว่าเป็นมนุษย์/ผู้เชี่ยวชาญ"
    if intent != "advice":
        added = [w for w in ADVICE_WORDS if w in text and w not in base]
        if added:
            return [], f"เพิ่มคำแนะนำที่ผู้ใช้ไม่ได้ขอ {added}"
    q_out = sum(bool(QUESTION_RE.search(p)) for p in parts)
    q_base = sum(bool(QUESTION_RE.search(p)) for p in cands[choice]["parts"])
    if q_out > max(1, q_base):
        return [], f"ถามเกิน 1 ข้อ ({q_out})"
    draft = cands[0]["parts"]
    if q_out == 0 and any(QUESTION_RE.search(p) for p in draft):
        return [], "ร่างของระบบชวนคุยต่อ แต่คำตอบนี้ไม่มีคำถาม (บทสนทนาจะสะดุด)"
    echo = _common(draft[0], user_text) if draft else 0
    if echo >= 6 and _common(parts[0], user_text) < echo * 0.6:
        return [], "ร่างทวนคำของผู้ใช้ในกล่องแรก แต่คำตอบนี้ทวนหาย"
    if "**" in text or "#" in text or re.search(r"^\s*[-•\d]+[.)]?\s", text):
        return [], "มีตัวหนา/หัวข้อ/ลิสต์"
    from .story import PEOPLE
    said = user_text + " " + base
    if any(p in text and p not in said for p in PEOPLE if len(p) >= 2 and p not in ("มีคน",)):
        return [], "พูดถึงคนที่ผู้ใช้ไม่ได้เล่า"
    return parts, ""


SYSTEM = (
    "คุณเป็น 'ผู้เลือกและเกลาคำตอบ' ของแชทบอทรับฟังวัยรุ่นไทย ไม่ใช่ผู้เขียนคำตอบใหม่\n"
    "งาน: อ่านข้อความล่าสุดของผู้ใช้ แล้วเลือกคำตอบจากรายการ 1 ตัวที่เข้ากับสิ่งที่ผู้ใช้เล่ามากที่สุด "
    "(ตัวเลือก 0 คือร่างของระบบ ใช้เมื่อไม่มีตัวไหนตรงกว่า)\n"
    "จากนั้นปรับคำของตัวที่เลือกเล็กน้อย (ไม่เกินราว 30%) ให้เข้ากับรายละเอียดที่ผู้ใช้เล่า เช่น ใช้คำเรียกเรื่องหรือคนแบบเดียวกับผู้ใช้\n"
    "กฎเหล็ก: คงความหมายและโครงสร้างเดิม ห้ามเพิ่มคำแนะนำ ข้อเท็จจริง หรือคำถามใหม่ ถามได้ไม่เกิน 1 ข้อ "
    "ห้ามวินิจฉัยโรค ห้ามพูดถึงยา ห้ามเพิ่มหรือแก้เบอร์โทร ห้ามอ้างว่าเป็นมนุษย์หรือนักจิตวิทยา ห้ามพูดถึงคนหรือเรื่องที่ผู้ใช้ไม่ได้เล่า "
    "ใช้ภาษาพูดอบอุ่น เรียกผู้ใช้ว่า 'คุณ' ลงท้าย 'ครับ' ไม่ใช้ตัวหนา หัวข้อ หรือลิสต์\n"
    "ถ้าร่าง (ตัวเลือก 0) ทวนคำพูดของผู้ใช้ในกล่องแรก กล่องแรกของคุณต้องทวนคำพูดนั้นด้วย "
    "และถ้าร่างมีคำถามชวนคุยต่อ คำตอบของคุณต้องมีคำถาม 1 ข้อเสมอ (ถ้าตัวที่เลือกไม่มีคำถาม ให้ใช้ตัวเลือก 0 แทน)\n"
    'ตอบเป็น JSON เท่านั้น: {"choice": เลข, "reply_parts": ["กล่อง 1", "กล่อง 2"], "used_user_details": ["คำของผู้ใช้ที่หยิบมาใช้"]}\n'
    "reply_parts มี 1-3 กล่อง จำนวนกล่องเท่ากับตัวที่เลือก"
)


def build_prompt(history: list[dict], cands: list[dict], intent: str | None) -> str:
    convo = "\n".join(("ผู้ใช้: " if m["sender"] == "user" else "บอท: ") + m["content"] for m in history[-6:])
    lines = [f"[{i}] {c.get('about') or ''}\n    " + " / ".join(c["parts"]) for i, c in enumerate(cands)]
    ask = "ผู้ใช้ขอคำแนะนำ" if intent == "advice" else "ผู้ใช้ยังไม่ได้ขอคำแนะนำ (ห้ามเพิ่มคำแนะนำ)"
    # ตัดข้อมูลส่วนตัวออกก่อนส่งออกนอกโปรเซส (Ollama ในเครื่องก็ตัดเหมือนกัน เผื่อ OLLAMA_URL ชี้ไปเครื่องอื่น)
    return (f"บทสนทนาล่าสุด (ข้อความผู้ใช้อาจพิมพ์ผิด ใช้สแลง หรือพูดอ้อม):\n{scrub(convo)}\n\n{ask}\n\n"
            "ตัวเลือกคำตอบ (คั่นกล่องด้วย / ):\n" + "\n".join(lines))


def call_ollama_json(system: str, prompt: str, temperature: float = TEMPERATURE, timeout: float | None = None) -> dict:
    base = os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/")
    body = json.dumps({"model": os.environ.get("OLLAMA_MODEL", "gemma4:26b"),
                       "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                       "stream": False, "format": "json", "think": False, "keep_alive": "30m",
                       "options": {"temperature": temperature, "num_ctx": int(os.environ.get("OLLAMA_NUM_CTX", "4096"))}}).encode("utf-8")
    req = urllib.request.Request(f"{base}/api/chat", data=body, method="POST", headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout or float(os.environ.get("OLLAMA_TIMEOUT", "90"))) as r:
        return json.loads(json.loads(r.read().decode("utf-8"))["message"]["content"])


def call_llm_json(prov: str, system: str, prompt: str) -> dict:
    if prov == "ollama":
        return call_ollama_json(system, prompt)
    from .ai import _call_gemini
    text = _call_gemini(system, [{"role": "user", "parts": [{"text": prompt}]}], max_tokens=2048,
                        temperature=TEMPERATURE, timeout=int(os.environ.get("GEMINI_TIMEOUT", "20")))
    m = re.search(r"\{[\s\S]*\}", text)
    return json.loads(m.group(0) if m else text)


def candidates(draft: dict, refs: list[dict]) -> list[dict]:
    """ตัวเลือก: [0] ร่างของระบบ + คำตอบที่อนุมัติแล้วจากคลัง (ผู้ใช้ขอคำแนะนำ -> ใส่ทางเลือก 2 ข้อแรก + คำเตือนความปลอดภัย)"""
    advice = draft.get("intent") == "advice"
    out = [{"parts": list(draft["parts"]), "about": "ร่างของระบบ", "topic": draft.get("topic"), "id": "draft"}]
    for r in refs:
        parts = list(r["reply_parts"])
        if advice and r.get("options"):
            parts = parts[:1] + [f"อย่างแรก {r['options'][0]}"] + ([f"อย่างที่สอง {r['options'][1]}"] if len(r["options"]) > 1 else [])
        if advice and r.get("safety"):
            parts = parts[:MAX_BUBBLES - 1] + [r["safety"]]
        ex = " | ".join(r.get("examples", [])[:2])
        out.append({"parts": [p for p in parts if p][:MAX_BUBBLES], "about": f"(ใช้กับเรื่องแบบ: {ex})" if ex else "",
                    "topic": r["topic"], "id": r["id"]})
    return out


def reply(history: list[dict], draft: dict, sentiment: str, meta: dict, result: dict, prov: str) -> dict:
    from . import rag_v39
    from .ai import _SAFETY_REASONS, _mark_safety_block, _model
    meta["route"] = "rule"
    if confidence(draft, history) == "high":
        return result
    last = next((m["content"] for m in reversed(history) if m["sender"] == "user"), "")
    conf = draft.get("confidence")
    sure = draft.get("topic") if conf is not None and conf >= CONF_SURE else None  # ไม่มั่นใจหัวข้อ -> ไม่กรองตามหัวข้อ ให้ LLM เทียบเอง
    try:
        refs = rag_engine.retrieve(last, sure, draft.get("secondary_topic") if sure else None, sentiment,
                                   draft.get("intent"), n=MAX_CANDIDATES)
    except Exception as err:  # noqa: BLE001
        print(f"ค้นคลัง (v39) ไม่สำเร็จ: {type(err).__name__}: {err}")
        refs = []
    meta["rag_refs"] = [r["id"] for r in refs]
    meta["rag_layer"] = rag_v39.last_info.get("layer")
    used = {m["content"] for m in history if m["sender"] == "ai"}
    refs = [r for r in refs if r.get("reply_parts") and not all(p in used for p in r["reply_parts"])]  # ไม่ส่งคำตอบที่พูดไปแล้ว
    if not refs:
        return result  # ไม่มีคำตอบในคลังที่เกี่ยว -> ร่างของระบบ (ไม่เรียก LLM)
    cands = candidates(draft, refs)
    t0 = time.perf_counter()
    try:
        out = call_llm_json(prov, SYSTEM, build_prompt(history, cands, draft.get("intent")))
        parts, why = validate_adapt(out, cands, last, draft.get("intent"))
    except Exception as err:  # noqa: BLE001  ล่ม ช้า JSON พัง -> ร่างของระบบ
        out, parts, why = None, [], f"เรียก LLM ไม่สำเร็จ: {type(err).__name__}: {err}"
    meta["llm_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    if not parts:
        print(f"select & adapt ไม่ผ่าน ({why}) ใช้ร่างของระบบ")
        meta["route"] = "fallback"
        if why.startswith(_SAFETY_REASONS):
            _mark_safety_block(why)
        return {**result, "route": "fallback", "fallback_reason": why, "llm_ms": meta["llm_ms"]}
    ch = cands[int(out["choice"])]
    out_meta = {**meta, "route": "rag_select", "choice": ch["id"]}
    if ch["id"] != "draft" and ch.get("topic") in KNOWLEDGE and (draft.get("topic") is None or (conf or 0) < CONF_SURE):
        out_meta["topic"], out_meta["topic_source"] = ch["topic"], "rag"  # RAG เข้าใจเรื่องที่กฎจับไม่ได้
    model = os.environ.get("OLLAMA_MODEL", "gemma4:26b") if prov == "ollama" else _model()
    return {**out_meta, "reply_text": "\n\n".join(parts), "reply_parts": parts,
            "model_name": f"rule-based+{prov}-select", "model_version": model}
