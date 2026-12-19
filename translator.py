"""
翻译核心模块 / โมดูลแปลภาษาหลัก (Translator Module)
负责语系识别、群聊噪声过滤、调用 Google Gemini 4 Helium 实现简体中文 ⇄ 泰语互译
ทำหน้าที่ตรวจจับภาษา, กรองคำสั่งในกลุ่ม, และแปลภาษา จีนตัวย่อ ⇄ ไทย ผ่าน Gemini 4 Helium
"""
from collections import OrderedDict
import re
import threading
from google import genai
from google.genai import types
import config

# 预编译正则，减少高频消息匹配开销
_THAI_RE = re.compile(r'[\u0e00-\u0e7f]')
_CHINESE_RE = re.compile(r'[\u4e00-\u9fa5]')


def is_thai(text: str) -> bool:
    """
    判断文字是否包含泰文字符 / ตรวจสอบว่ามีตัวอักษรภาษาไทยหรือไม่
    Unicode range: U+0E00 - U+0E7F
    """
    return bool(_THAI_RE.search(text))


def is_chinese(text: str) -> bool:
    """
    判断文字是否包含中文字符 / ตรวจสอบว่ามีตัวอักษรภาษาจีนหรือไม่
    Unicode range: U+4E00 - U+9FA5
    """
    return bool(_CHINESE_RE.search(text))


def build_system_instruction(gender: str = 'neutral') -> str:
    """
    根据发言者性别动态构造针对性的系统提示词 / สร้าง System Instruction ตามเพศของผู้พูด
    :param gender: 'male', 'female', 或 'neutral'
    """
    if gender == 'male':
        gender_directive = "Speaker is MALE: for Thai use 'ครับ' and 'ผม'; never 'ค่ะ/คะ' or slash options."
    elif gender == 'female':
        gender_directive = "Speaker is FEMALE: for Thai use 'ค่ะ' ('คะ' for questions) and 'ดิฉัน'/'ฉัน'; never 'ครับ' or slash options."
    else:
        gender_directive = "Speaker gender unspecified: for Thai use polite business Thai, omit pronoun or use 'ทางเรา', particle 'ครับ'; never slash options."

    return (
        "Direct real-time translator between Simplified Chinese and Thai.\n"
        "Rules:\n"
        "1. Output ONLY the raw translation. Nothing else.\n"
        "2. NO explanations, notes, filler, thoughts, meta-commentary, or alternative/slash options (e.g. 'ครับ/ค่ะ', 'ผม/ฉัน').\n"
        f"3. {gender_directive}\n"
        "4. Target Chinese must be Simplified Chinese (简体中文).\n"
        "5. Do not add quotation marks unless present in the source."
    )


def clean_translation(result: str, original: str) -> str:
    """
    清洗模型输出，杜绝任何解释性文字、思考残留或多余引号泄露到群聊中
    """
    if not result:
        return ""
    lines = [l.strip() for l in result.strip().splitlines() if l.strip()]
    if not lines:
        return ""

    content_lines = []
    for l in lines:
        if l.startswith(('---', '===', '___')):
            break
        lower = l.lower()
        if any(lower.startswith(p) for p in (
            '*wait', 'wait,', 'note:', 'notes:', 'explanation:', 'here is', 'translation:',
            'vocabulary', 'breakdown:', 'role:', 'task:', "let's", 'actually,', 'since gender',
            'better neutral', 'or neutral:', 'or:'
        )):
            continue
        content_lines.append(l)

    if not content_lines:
        content_lines = [lines[0]]

    text = "\n".join(content_lines).strip()

    orig = original.strip()
    orig_quoted = (
        (orig.startswith('"') and orig.endswith('"')) or
        (orig.startswith('“') and orig.endswith('”')) or
        (orig.startswith("'") and orig.endswith("'"))
    )
    if not orig_quoted:
        if (text.startswith('"') and text.endswith('"')) or (text.startswith('“') and text.endswith('”')) or (text.startswith("'") and text.endswith("'")):
            text = text[1:-1].strip()

    return text


class GeminiTranslator:
    """
    Gemini 翻译器封装类 / คลาสจัดการการแปลภาษาด้วย Gemini
    支持主模型与备用模型自动故障转移 / รองรับการสลับโมเดลสำรองอัตโนมัติเมื่อเกิดข้อผิดพลาด
    """

    def __init__(self, cache_capacity: int = 256):
        self.client = genai.Client(api_key=config.GEMINI_API_KEY)
        self.model = config.GEMINI_MODEL
        self.fallback_model = config.GEMINI_FALLBACK_MODEL
        self._cache_capacity = cache_capacity
        self._cache: OrderedDict[tuple[str, str, str], str] = OrderedDict()
        self._cache_lock = threading.Lock()
        
        # 预设不同性别配置，避免每次调用重复构建
        self.configs = {
            g: types.GenerateContentConfig(
                system_instruction=build_system_instruction(g),
                temperature=0.0,
                thinking_config=types.ThinkingConfig(thinking_budget=0)
            )
            for g in ('male', 'female', 'neutral')
        }
        self.fallback_configs = {
            g: types.GenerateContentConfig(
                system_instruction=build_system_instruction(g),
                temperature=0.0
            )
            for g in ('male', 'female', 'neutral')
        }

    def _cache_get(self, key: tuple[str, str, str]) -> str | None:
        with self._cache_lock:
            val = self._cache.get(key)
            if val is not None:
                self._cache.move_to_end(key)
            return val

    def _cache_set(self, key: tuple[str, str, str], value: str) -> None:
        if len(key[0]) > 200:
            return
        with self._cache_lock:
            self._cache[key] = value
            self._cache.move_to_end(key)
            if len(self._cache) > self._cache_capacity:
                self._cache.popitem(last=False)

    def translate(self, text: str, target_lang: str, gender: str = 'neutral') -> str | None:
        """
        调用 Gemini API 进行高质量翻译 / เรียกใช้ Gemini API เพื่อแปลภาษา
        :param text: 待翻译原文 / ข้อความต้นฉบับ
        :param target_lang: 目标语言 / ภาษาปลายทาง (เช่น 'Simplified Chinese (简体中文)', 'Thai (ภาษาไทย)')
        :param gender: 发言者性别 ('male', 'female', 'neutral')
        :return: 翻译结果字符串，失败则返回 None / ข้อความที่แปลแล้ว หรือ None หากล้มเหลว
        """
        if gender not in self.configs:
            gender = 'neutral'

        cache_key = (text, target_lang, gender)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached

        gen_config = self.configs[gender]
        fallback_gen_config = self.fallback_configs[gender]

        prompt = f"Translate to {target_lang}:\n{text}"
        try:
            response = self.client.models.generate_content(
                model=self.model, contents=prompt, config=gen_config
            )
            if response.text:
                cleaned = clean_translation(response.text, text)
                if cleaned:
                    self._cache_set(cache_key, cleaned)
                return cleaned
            return None
        except Exception as e:
            print(f"[Gemini 错误 / ข้อผิดพลาด] 主模型 / โมเดลหลัก ({self.model}) 失败: {e}")
            if "404" in str(e) or "not found" in str(e).lower() or "quota" in str(e).lower():
                print(f"[Gemini 切换 / สลับโมเดล] 自动启用备用模型 / เปลี่ยนเป็นโมเดลสำรอง: {self.fallback_model}...")
                try:
                    response = self.client.models.generate_content(
                        model=self.fallback_model, contents=prompt, config=fallback_gen_config
                    )
                    if response.text:
                        cleaned = clean_translation(response.text, text)
                        if cleaned:
                            self._cache_set(cache_key, cleaned)
                        return cleaned
                    return None
                except Exception as fallback_e:
                    print(f"[Gemini 备用模型错误 / ข้อผิดพลาดโมเดลสำรอง] {fallback_e}")
            return None


# 全局翻译器单例 / อินสแตนซ์ตัวแปลภาษาแบบโกลบอล
translator = GeminiTranslator()


def translate_message(text: str, gender: str = 'neutral') -> str | None:
    """
    群聊消息处理流程 / ขั้นตอนการประมวลผลข้อความในกลุ่ม:
    1. 忽略指令与链接 / กรองและข้ามคำสั่งและลิงก์ URL
    2. 自动识别泰语/中文并执行双向互译 / ตรวจจับภาษาไทย/จีน และแปลสองทิศทาง
    3. 添加国旗标签并返回 / ใส่แท็กธงชาติและส่งกลับผลลัพธ์
    :param text: 消息原文
    :param gender: 发言者性别 ('male', 'female', 'neutral')
    """
    if not text:
        return None

    # 1. 忽略群聊常见指令 (/, !, #) 与网址 (http://, https://) / ข้ามคำสั่งและลิงก์
    if text.startswith(('/', '!', '#', 'http://', 'https://')):
        return None

    # 2. 泰语 -> 简体中文 / ภาษาไทย -> ภาษาจีนตัวย่อ
    if is_thai(text):
        translated = translator.translate(text, "Simplified Chinese (简体中文)", gender=gender)
        if translated:
            return f"🇹🇭 -> 🇨🇳 :\n{translated}"

    # 3. 中文 -> 泰语 / ภาษาจีน -> ภาษาไทย
    elif is_chinese(text):
        translated = translator.translate(text, "Thai (ภาษาไทย)", gender=gender)
        if translated:
            return f"🇨🇳 -> 🇹🇭 :\n{translated}"

    return None
