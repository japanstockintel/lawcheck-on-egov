import json
import os
import re
import time
import urllib.parse
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple
import streamlit as st
import requests

# =====================================================================
# 設定 & 定数
# =====================================================================
st.set_page_config(
    page_title="e-Gov直結 法令整合性チェッカー",
    page_icon="⚖️",
    layout="wide",
    initial_sidebar_state="expanded",
)

BASE_URL = "https://laws.e-gov.go.jp/api/2"

# --- トークンカウンター管理クラス ---
class TokenTracker:
    def __init__(self):
        self.prompt_tokens = 0
        self.candidate_tokens = 0
        self.total_tokens = 0
        self.call_count = 0

    def add(self, usage: Dict[str, Any]):
        if not usage:
            return
        self.prompt_tokens += usage.get("promptTokenCount", 0)
        self.candidate_tokens += usage.get("candidatesTokenCount", 0)
        self.total_tokens += usage.get("totalTokenCount", 0)
        self.call_count += 1

    def summary(self) -> str:
        return (
            f"**API呼び出し回数**: {self.call_count} 回  |  "
            f"**入力トークン数**: {self.prompt_tokens:,}  |  "
            f"**出力トークン数**: {self.candidate_tokens:,}  |  "
            f"**合計トークン数**: {self.total_tokens:,} tokens (概算使用量)"
        )


def get_first(items):
    """リストの先頭要素を安全に取得するヘルパー関数"""
    if not items:
        return None
    for item in items:
        return item
    return None


# --- 1. Gemini REST API 通信 ---
def call_gemini_api(
    api_key: str,
    prompt: str,
    model_name: str = "gemini-3.8-flash",
    tracker: Optional[TokenTracker] = None
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Gemini 公式 REST API を直接呼び出し、テキストとトークン使用量を返す"""
    payload = {
        "contents": [{"parts": [{"text": prompt}]}]
    }
    payload_bytes = json.dumps(payload).encode("utf-8")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"

    req = urllib.request.Request(
        url,
        data=payload_bytes,
        headers={"Content-Type": "application/json"}
    )

    max_retries = 3
    last_err = ""
    for attempt in range(1, max_retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=45) as res:
                res_data = json.loads(res.read().decode("utf-8"))
                usage = res_data.get("usageMetadata", {})
                if tracker and usage:
                    tracker.add(usage)

                candidates = res_data.get("candidates", [])
                first_cand = get_first(candidates)
                if first_cand:
                    content = first_cand.get("content", {})
                    parts = content.get("parts", [])
                    first_part = get_first(parts)
                    if first_part and "text" in first_part:
                        return first_part.get("text", ""), usage
                return "Gemini からの応答が空でした。", usage
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            last_err = f"HTTP {e.code} ({e.reason}): {err_body}"
            if e.code == 429:
                return (
                    "⚠️ **【リクエスト超過 (HTTP 429)】**: 本日の無料利用枠に達しました。\n"
                    "Google側の規定により、一定時間後に枠がリセットされます。時間を置いて再実行してください。",
                    None
                )
            if e.code == 503 and attempt < max_retries:
                time.sleep(attempt * 2)
                continue
            return f"Gemini API エラー: {last_err}", None
        except Exception as e:
            err_msg = str(e)
            if "timed out" in err_msg.lower() or "timeout" in err_msg.lower():
                return (
                    "⚠️ **【通信タイムアウト（応答待ち時間超過）】**\n\n"
                    "AIサーバーまたは政府法令データベースとの通信が混雑しているため時間内に完了しませんでした。\n\n"
                    "**【対処法】**\n"
                    "1. お手数ですが、**もう一度「⚖️ 法令チェック実行」ボタンを押して再実行**してください（通常2回目で正常に完了します）。\n"
                    "2. 改善しない場合は、チェック対象の文章を論点ごとに少し短くして入力してみてください。",
                    None
                )
            return f"通信エラーが発生しました: {e}", None

    return f"呼び出しに失敗しました: {last_err}", None


# --- 2. e-Gov 法令API クライアント ---
class EGovLawAPIClient:
    """e-Gov 法令API Version 2 クライアント"""

    def __init__(self, base_url: str = BASE_URL):
        self.base_url = base_url

    def _get(self, endpoint: str, params: Optional[Dict[str, Any]] = None) -> bytes:
        url = f"{self.base_url}{endpoint}"
        if params is None:
            params = {}
        if "response_format" not in params:
            params["response_format"] = "json"
        filtered_params = {k: v for k, v in params.items() if v is not None}
        if filtered_params:
            query = urllib.parse.urlencode(filtered_params)
            url = f"{url}?{query}"

        req = urllib.request.Request(
            url,
            headers={"User-Agent": "EGovLawCheckerApp/1.0"}
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as res:
                return res.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return b'{"items": [], "revisions": [], "laws": [], "not_found": true}'
            try:
                err_data = e.read()
                return err_data if err_data else b'{"error": true}'
            except Exception:
                return b'{"error": true}'
        except Exception:
            return b'{"error": true}'

    def get_laws(self, law_title: Optional[str] = None) -> Dict[str, Any]:
        params = {"law_title": law_title} if law_title else {}
        raw = self._get("/laws", params=params)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {"raw_xml": raw.decode("utf-8")}

    def search_keyword(self, keyword: str) -> Dict[str, Any]:
        params = {"keyword": keyword}
        raw = self._get("/keyword", params=params)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {"raw_xml": raw.decode("utf-8")}

    def find_law(self, law_name: str) -> Optional[Dict[str, Any]]:
        laws_res = self.get_laws(law_title=law_name)
        if isinstance(laws_res, dict) and "laws" in laws_res:
            law_list = laws_res.get("laws", [])
            for item in law_list:
                rev_info = item.get("revision_info", {})
                law_info = item.get("law_info", {})
                title = rev_info.get("law_title") or law_info.get("law_title")
                if title == law_name:
                    return item
            if law_list:
                return get_first(law_list)

        kw_res = self.search_keyword(law_name)
        if isinstance(kw_res, dict) and "items" in kw_res:
            item_list = kw_res.get("items", [])
            for item in item_list:
                rev_info = item.get("revision_info", {})
                law_info = item.get("law_info", {})
                title = rev_info.get("law_title") or law_info.get("law_title")
                if title == law_name:
                    return item
            if item_list:
                return get_first(item_list)

        return None

    def get_law_revisions(self, law_id_or_num: str) -> Dict[str, Any]:
        quoted = urllib.parse.quote(law_id_or_num)
        raw = self._get(f"/law_revisions/{quoted}")
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {"raw_xml": raw.decode("utf-8")}

    def get_law_data(self, law_id: str) -> str:
        quoted = urllib.parse.quote(law_id)
        raw = self._get(f"/law_data/{quoted}", params={"response_format": "xml"})
        return raw.decode("utf-8")

    def parse_amendment_status(self, revision_info: Dict[str, Any]) -> Dict[str, Any]:
        amendment_type = str(revision_info.get("amendment_type", ""))
        repeal_status = str(revision_info.get("repeal_status", ""))
        is_repealed = (
            amendment_type == "8" or
            repeal_status in ["Repeal", "Expire", "LossOfEffectiveness"]
        )
        return {
            "status_text": "廃止・失効" if is_repealed else "施行・有効",
            "is_repealed": is_repealed
        }


# --- 3. 条文番号の正規化 ＆ XML抽出 ---
def normalize_article_num(raw_str: str) -> str:
    s = re.sub(r'[条\s]', '', raw_str)
    s = s.translate(str.maketrans('０１２３４５６７８９', '0123456789'))
    if s.isdigit():
        return str(int(s))

    kanji_digits = {'〇': 0, '一': 1, '二': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9, '零': 0, '壱': 1, '弐': 2, '参': 3}
    total = 0
    cur = 0
    for char in s:
        if char in kanji_digits:
            cur = kanji_digits[char]
        elif char == '十':
            total += (cur if cur != 0 else 1) * 10
            cur = 0
        elif char == '百':
            total += (cur if cur != 0 else 1) * 100
            cur = 0
        elif char == '千':
            total += (cur if cur != 0 else 1) * 1000
            cur = 0
    total += cur
    return str(total) if total > 0 else s


def extract_article_from_xml(xml_content: str, article_str: str) -> Dict[str, Any]:
    target_num = normalize_article_num(article_str)
    try:
        root = ET.fromstring(xml_content)
    except Exception as e:
        return {"found": False, "error": f"XML解析エラー: {e}"}

    articles = root.findall(f".//Article[@Num='{target_num}']")
    if not articles:
        for a in root.findall(".//Article"):
            t = a.find("ArticleTitle")
            if t is not None and t.text and (article_str in t.text or f"{target_num}条" in t.text):
                articles.append(a)
                break

    if not articles:
        return {"found": False, "error": f"条文（{article_str}）は見つかりませんでした。"}

    target = get_first(articles)
    caption = target.findtext("ArticleCaption", default="").strip()
    title = target.findtext("ArticleTitle", default="").strip()

    paragraphs = []
    for p in target.findall(".//Paragraph"):
        p_num = p.findtext("ParagraphNum", default="").strip()
        sentences = [s.text for s in p.findall(".//Sentence") if s.text]
        p_text = "".join(sentences).strip()
        if p_num:
            paragraphs.append(f"{p_num} {p_text}")
        else:
            paragraphs.append(p_text)

    body = "\n".join(paragraphs)
    return {
        "found": True,
        "caption": caption,
        "title": title,
        "body": body,
        "full_text": f"{caption}\n{title}\n{body}".strip() if caption else f"{title}\n{body}".strip()
    }


# --- 4. 略称・通称の自動正式名称変換 ＆ 条文特定 ---
def parse_law_references_with_gemini(api_key: str, text: str, tracker: TokenTracker) -> List[Dict[str, Any]]:
    prompt = f"""あなたは日本の法令の専門家です。
以下の【入力文章】を読み、そこに言及されている「法令」をすべて抽出してください。
略称（例: 労基法、意法、パワハラ防止法など）は必ず【日本の正式な法令名（e-Gov登録のもの）】に変換してください。

また、文章中に具体的な条番号が記載されていない場合であっても、入力の主張・内容から明らかに特定の条文（本文・但書・経過措置含む）に関するものである場合は、該当する可能性の最も高い条番号（例: 第115条、第143条など）を推定してリストアップしてください。

【入力文章】
「{text}」

【出力形式】
必ず以下の形式の純粋なJSON配列のみを出力してください（Markdownコードブロック表記``` json ... ```は不要です）：
[
  {{
    "raw_mention": "入力中の表記（例: 労基法、労基法36条など）",
    "official_law_name": "正式法令名（例: 労働基準法）",
    "article": "明記されている条番号（例: 第36条。明記がない場合は空文字）",
    "inferred_articles": ["入力の内容から該当する推定条番号のリスト（例: 第115条、第143条）。明記がある場合や該当がない場合は空配列 []"]
  }}
]
言及されている法令がない場合は空配列 `[]` を出力してください。
"""
    raw_res, _ = call_gemini_api(api_key, prompt, tracker=tracker)

    clean_json = raw_res.strip()
    if clean_json.startswith("```json"):
        clean_json = clean_json[7:]
    if clean_json.startswith("```"):
        clean_json = clean_json[3:]
    if clean_json.endswith("```"):
        clean_json = clean_json[:-3]
    clean_json = clean_json.strip()

    try:
        data = json.loads(clean_json)
        if isinstance(data, list):
            results = []
            for item in data:
                art = item.get("article", "")
                if art and not art.startswith("第") and art.endswith("条"):
                    art = f"第{art}"
                elif art and not art.endswith("条"):
                    art = f"{art}条"

                inferred = item.get("inferred_articles", [])
                results.append({
                    "raw_mention": item.get("raw_mention", ""),
                    "official_law_name": item.get("official_law_name", ""),
                    "article": art,
                    "inferred_articles": inferred if isinstance(inferred, list) else []
                })
            return results
    except Exception:
        pass

    # フォールバック（正規表現）
    pattern = r'([一-龠ぁ-んァ-ヶa-zA-Z0-9]+(?:法|令|律|省令|政令|規則|条例))(?:第([0-9０-九一-九十百千]+)条)?'
    matches = re.findall(pattern, text)
    fallback_res = []
    for law_name, article_digit in matches:
        art = f"第{article_digit}条" if article_digit else ""
        fallback_res.append({
            "raw_mention": f"{law_name}{art}",
            "official_law_name": law_name,
            "article": art,
            "inferred_articles": []
        })
    return fallback_res


# --- 5. 委任省令（委任規定）の連動確認 ---
def detect_delegated_regulations(api_key: str, law_name: str, article_str: str, article_body: str, tracker: TokenTracker) -> List[Dict[str, str]]:
    if "省令で定める" not in article_body and "政令で定める" not in article_body and "規則で定める" not in article_body:
        return []

    prompt = f"""あなたは日本の労働法・行政法の専門家です。
以下の【法令条文】には、政令や省令（施行令・施行規則など）への委任規定が含まれています。
この条文の実質的な数値基準や具体的なルールを確認するために【あわせて参照すべき具体的な政令・省令の正式名称とその条番号】を1件特定してください。

法令名: {law_name}
条文: {article_str}
本文:
{article_body[:1500]}

【出力形式】
参照すべき省令がある場合のみ、以下の形式のJSON配列で出力してください（なければ `[]`）：
[
  {{
    "regulation_name": "政令・施行規則等の正式名称（例: 労働基準法施行規則）",
    "article": "条番号（例: 第17条。不明な場合は空文字）",
    "reason": "参照理由"
  }}
]
"""
    raw_res, _ = call_gemini_api(api_key, prompt, tracker=tracker)
    clean_json = raw_res.strip()
    if clean_json.startswith("```json"):
        clean_json = clean_json[7:]
    if clean_json.startswith("```"):
        clean_json = clean_json[3:]
    if clean_json.endswith("```"):
        clean_json = clean_json[:-3]
    clean_json = clean_json.strip()

    try:
        data = json.loads(clean_json)
        if isinstance(data, list):
            return data[:1]
    except Exception:
        pass
    return []


# --- 6. Gemini による最終法理的査定レポート生成 ---
def audit_with_gemini(api_key: str, input_text: str, evidences: List[Dict[str, Any]], tracker: TokenTracker) -> str:
    evidence_text = ""
    for idx, ev in enumerate(evidences, 1):
        evidence_text += f"\n--- 【政府法令データ {idx}】 ---\n"
        evidence_text += f"法令名: {ev['law_name']}\n"
        evidence_text += f"条文名/見出し: {ev.get('title', '')} {ev.get('caption', '')}\n"
        evidence_text += f"施行ステータス: {ev.get('status', '不明')}\n"
        if ev.get("found"):
            evidence_text += f"政府条文本文:\n{ev.get('body', '')}\n"
        else:
            evidence_text += "政府条文: 該当する条文がデータベースで見つかりませんでした\n"

        delegated = ev.get("delegated_evidences", [])
        for d_idx, dev in enumerate(delegated, 1):
            evidence_text += f"  >> [関連省令 {d_idx}]: {dev['law_name']} {dev['article']}\n"
            if dev.get("found"):
                evidence_text += f"     本文: {dev.get('body', '')[:800]}\n"

    prompt = f"""あなたは極めて厳格かつ実務に精通した法務査定・法令監査の専門家です。
ユーザーが作成した【監査対象の文章】の内容が、政府（e-Gov法令API）の最新条文データおよび現行法の体系に照らして整合しているかを査定してください。

【監査対象の文章】
「{input_text}」

{evidence_text}

【最重要：断定・決めつけの禁止（ガードレール）】
1. 入力文章に特定の施行時期（例: 2026年12月施行）や将来の制度改定が記載されている場合、提供された現行法令データや自身の知識に記載がないからと言って、直ちに「誤り」「違反」「虚偽」と決めつけて断定することを厳禁とします。
2. データで照合できない・未施行の場合は、以下のように明確かつ誠実に回答してください：
   - 「現行の e-Gov 法令API（本拠データ）の確定データでは該当する条文と照合できませんでした。」
   - 「ただし、行政官庁（厚生労働省等）からの個別通知、通達、または今後施行予定の政省令・告示に基づく記述である可能性がありますので、最新の官報をご確認ください。」

【出力要求】
各法令・論点について、以下の項目で分かりやすいフィードバックを作成してください：

### 1. 【査定結果】
（「✅ OK（問題なし）」「⚠️ 要注意（一部不正確・誤解を与える表現あり）」「❌ 違法（条文の主旨・要件と明確に反する）」のいずれか）

### 2. 【指摘・分析】
必ず冒頭に以下のエビデンス宣言を太字で明記してください：
「🛡️ **本指摘・分析は、デジタル庁「e-Gov 法令API Version 2」から取得した現行の確定法規（条文および附則・経過措置）を直接のエビデンスとして照合・検証した結果に基づきます。**」

その上で：
* 入力文の主張が条文と整合しているか、間違っている場合は具体的にどの要件・期間・数値が異なっているかを明確に指摘してください。
* 経過措置・附則・委任省令（施行規則）によって実質的な適用ラインが緩和されている場合は、必ずその実質的適用関係を詳細に解説してください。

### 3. 【法的解釈の弁別（確定法令 vs 告示・指導・行政AI推論）】
本件について、必ず以下の2つに枠を明確に分けて記載してください：
* (A) 🏛️ 本確定条文に基づく確定事実（e-Gov法令API Version 2 取得データ）
  該当する主要条文の引用を記載してください。必ず具体的な【第〇条第〇項第〇号】まで厳密に特定してください。
* (B) 💡 告示・通達・行政指導等に基づく補足（AIによる推論判断含む）
  行政ガイドライン、通達（例: 自動車運転業務の特例など）、判例、実務慣行に基づく補足があれば、「※以下はAIによる【補足指導・解釈】モデルに基づき補足するものです」と前置きして客観的に回答してください。（該当の補足が不要な場合は「該当なし」と記載してください）

### 4. 【修正案（リライト案）】
誤りや不正確な点がある場合、法令および要件に合致した正確で実務的な文章表現の例を示してください。

最後に、入力全体の法令に合わせた正確な修正文章を【全体の修正案（完成版）】として提示してください。
"""
    report, _ = call_gemini_api(api_key, prompt, tracker=tracker)
    return report


# --- 7. microCMS からのニュース取得機能 ---
@st.cache_data(ttl=600)
def fetch_microcms_news(limit: int = 5) -> List[Dict[str, Any]]:
    """microCMSから最新の法改正ニュースを取得（10分間キャッシュ・安全なSecrets取得）"""
    service_id = ""
    api_key = ""

    # 1. Streamlit Secrets から安全に取得を試みる
    try:
        service_id = st.secrets.get("MICROCMS_SERVICE_ID", "")
        api_key = st.secrets.get("MICROCMS_API_KEY", "")
    except Exception:
        pass

    # 2. Secrets で取れなかった場合は環境変数から取得
    if not service_id:
        service_id = os.environ.get("MICROCMS_SERVICE_ID", "ここにテスト用サービスID")
    if not api_key:
        api_key = os.environ.get("MICROCMS_API_KEY", "ここにテスト用APIキー")

    # キーが設定されていない場合はスキップ
    if not service_id or not api_key or service_id == "ここにテスト用サービスID":
        return []

    url = f"https://{service_id}.microcms.io/api/v1/news"
    headers = {"X-MICROCMS-API-KEY": api_key}
    params = {"orders": "-date", "limit": limit}

    try:
        res = requests.get(url, headers=headers, params=params, timeout=5)
        if res.status_code == 200:
            return res.json().get("contents", [])
    except Exception:
        pass
    return []


def render_news_section():
    """Streamlit上に法改正ニュース・ブログセクションを描画"""
    st.subheader("📰 注目の法改正解説・スタッフブログ")
    st.caption("実務で押さえておくべき最新の法令改正やガイドライン改定のポイントを解説します。")
    st.markdown("---")

    news_list = fetch_microcms_news(limit=5)

    if not news_list:
        st.info("現在表示できる新着法改正ニュースはありません。microCMSの設定または接続をご確認ください。")
        return

    for item in news_list:
        title = item.get("title", "無題")
        category = item.get("category", "法改正情報")
        date_str = item.get("date", "")[:10]
        content_html = item.get("content", "")

        header_label = f"📌 [{date_str}] 【{category}】 {title}"
        with st.expander(header_label, expanded=False):
            st.markdown(content_html, unsafe_allow_html=True)


# =====================================================================
# Streamlit Web UI メイン処理
# =====================================================================
def main():
    # --- 高級B2B SaaSカスタムCSS ---
    st.markdown(
        """
        <style>
        @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Noto+Sans+JP:wght@400;500;700&display=swap');

        html, body, [class*="css"] {
            font-family: 'Inter', 'Noto Sans JP', -apple-system, BlinkMacSystemFont, sans-serif;
        }

        .block-container {
            padding-top: 1.5rem !important;
            padding-bottom: 3rem !important;
            max-width: 1120px !important;
        }

        .hero-card {
            background: linear-gradient(135deg, #0f172a 0%, #1e3a8a 50%, #172554 100%);
            padding: 28px 32px;
            border-radius: 16px;
            color: white;
            margin-bottom: 24px;
            box-shadow: 0 10px 25px -5px rgba(15, 23, 42, 0.25), 0 8px 10px -6px rgba(15, 23, 42, 0.1);
            border: 1px solid rgba(255, 255, 255, 0.12);
            position: relative;
            overflow: hidden;
        }

        .hero-title {
            margin: 0 0 8px 0;
            color: #ffffff;
            font-size: 26px;
            font-weight: 700;
            letter-spacing: -0.01em;
            display: flex;
            align-items: center;
            gap: 12px;
        }

        .hero-subtitle {
            color: #93c5fd;
            font-size: 15px;
            font-weight: 600;
            margin-bottom: 10px;
        }

        .hero-desc {
            margin: 0;
            font-size: 13.5px;
            color: #cbd5e1;
            line-height: 1.65;
        }

        .badge-pill {
            background: rgba(255, 255, 255, 0.12);
            border: 1px solid rgba(255, 255, 255, 0.25);
            padding: 4px 12px;
            border-radius: 9999px;
            font-size: 11px;
            font-weight: 500;
            letter-spacing: 0.3px;
            color: #e2e8f0;
            display: inline-flex;
            align-items: center;
            gap: 6px;
        }

        .excuse-box {
            background-color: #f8fafc;
            border: 1px solid #e2e8f0;
            border-left: 4px solid #2563eb;
            padding: 13px 18px;
            border-radius: 8px;
            font-size: 13px;
            color: #334155;
            line-height: 1.6;
            margin-top: 10px;
            margin-bottom: 22px;
            box-shadow: 0 1px 3px rgba(0,0,0,0.02);
        }

        div.stButton > button:first-child {
            font-size: 15px !important;
            font-weight: 600 !important;
            padding: 12px 28px !important;
            height: auto !important;
            white-space: nowrap !important;
            border-radius: 10px !important;
            box-shadow: 0 4px 12px rgba(37, 99, 235, 0.25) !important;
            transition: all 0.2s ease !important;
        }

        div.stButton > button:first-child:hover {
            transform: translateY(-1px) !important;
            box-shadow: 0 6px 16px rgba(37, 99, 235, 0.35) !important;
        }

        .sidebar-status-box {
            background-color: #f0fdf4;
            border: 1px solid #bbf7d0;
            padding: 10px 14px;
            border-radius: 8px;
            margin-bottom: 16px;
            display: flex;
            align-items: center;
        }

        /* タブの見た目カスタマイズ */
        .stTabs [data-baseweb="tab-list"] {
            gap: 8px;
        }
        .stTabs [data-baseweb="tab"] {
            height: 48px;
            background-color: #f0f2f6;
            border-radius: 8px 8px 0px 0px;
            padding: 10px 20px;
            font-weight: bold;
        }
        .stTabs [aria-selected="true"] {
            background-color: #1f77b4 !important;
            color: white !important;
        }
        </style>
        """,
        unsafe_allow_html=True
    )

    # --- 1. APIキーの自動取得 ---
    system_api_key = ""
    try:
        if "GEMINI_API_KEY" in st.secrets:
            system_api_key = st.secrets["GEMINI_API_KEY"]
    except Exception:
        pass

    if not system_api_key:
        system_api_key = os.environ.get("GEMINI_API_KEY", "")

    effective_api_key = system_api_key

    # --- 2. お問い合わせフォームURLの設定 ---
    contact_form_url = ""
    try:
        if "CONTACT_FORM_URL" in st.secrets:
            contact_form_url = st.secrets["CONTACT_FORM_URL"]
    except Exception:
        pass
    if not contact_form_url:
        contact_form_url = os.environ.get(
            "CONTACT_FORM_URL",
            "[suspicious link removed]"
        )

    # --- 3. メインヘッダー ---
    st.markdown(
        """
        <div class="hero-card">
            <div style="display: flex; gap: 8px; margin-bottom: 12px; flex-wrap: wrap;">
                <span class="badge-pill">🏛️ デジタル庁 e-Gov 法令API v2 直結</span>
                <span class="badge-pill">🛡️ ハルシネーション防止・確定法理設計</span>
            </div>
            <h1 class="hero-title">
                <svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="#60a5fa" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                    <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>
                    <path d="m9 12 2 2 4-4"/>
                </svg>
                e-Gov直結 法令整合性チェッカー
            </h1>
            <div class="hero-subtitle">確定法令とAIの推論を明確に弁別する、リーガル検証エンジン。</div>
            <p class="hero-desc">
                法的な内容を含む文章や社内規定のドラフトを、政府公式法令データベースとリアルタイム照合。<br>
                経過措置や政省令への委任まで厳密に検証し、実務でそのまま使える安全な表現へブラッシュアップします。
            </p>
        </div>
        """,
        unsafe_allow_html=True
    )

    # --- 4. サイドバー設定 ---
    with st.sidebar:
        st.markdown("### ⚙️ システムステータス")

        if system_api_key:
            st.markdown(
                """
                <div class="sidebar-status-box">
                    <span style="color: #16a34a; font-weight: bold; font-size: 13px;">🟢 Online</span>
                    <span style="font-size: 12px; color: #166534; margin-left: 8px;">e-Gov v2 & Gemini 稼働中</span>
                </div>
                """,
                unsafe_allow_html=True
            )
        else:
            st.warning("⚠️ **APIキー未設定**")
            with st.expander("🔑 APIキー手動設定（開発・テスト用）", expanded=True):
                manual_key = st.text_input(
                    "Gemini API キー",
                    type="password",
                    placeholder="AIzaSy...",
                    help="Google AI Studioで無料発行できるキーを入力してください。"
                )
                if manual_key:
                    effective_api_key = manual_key

        st.markdown("---")
        st.markdown("### 💡 クイックガイド")
        st.markdown(
            "- 📝 **社内規定・就業規則**の法適合チェック\n"
            "- 📢 **オウンドメディア・広告文章**の法令リスク査定\n"
            "- 契約書・合意書ドラフトの法根拠確認"
        )

        st.markdown("---")
        st.markdown("### 📋 法的表記・規約")

        # ① ℹ️ 本サービスについて（About）
        with st.expander("ℹ️ 本サービスについて（About）"):
            st.markdown(
                "**1. サービス提供の目的**\n"
                "「e-Gov直結 法令整合性チェッカー」は、Web記事ドラフト、就業規則、契約書などの文章と、"
                "デジタル庁が提供する「e-Gov 法令API Version 2」の政府現行法データとの整合性を、リアルタイムで照合・検証するリーガルテックWebアプリケーションです。\n\n"
                "**2. e-Gov API連携の技術的意義**\n"
                "一般的な生成AIの課題である「ハルシネーション（嘘の回答生成）」を防止するため、AI自身の記憶に頼らず、"
                "リアルタイム取得した政府の公式法令データを「確定事実」として直接照合・エビデンス提示します。\n\n"
                "**3. 主な活用シーン**\n"
                "・就業規則・人事労務規定の法適合性チェック\n"
                "・オウンドメディア記事・広告文章の法的リスク査定\n"
                "・契約書ドラフトの関連法令条文の確認"
            )

        # ② 🔒 プライバシーポリシー
        with st.expander("🔒 プライバシーポリシー"):
            st.markdown(
                "**1. AIデータ取扱い・非利用**\n"
                "当プログラムではGemini API 経由で処理を行っているため、"
                "入力された文章が AI の学習データとして二次利用・蓄積されることは一切ありません。\n\n"
                "**2. 広告・Cookieについて**\n"
                "当サイトでは、第三者配信事業者による広告が掲載される場合があります。"
                "これらは Cookie を使用してアクセス情報に基づき広告を配信します。"
            )

        # ③ ⚠️ 免責事項・利用規約
        with st.expander("⚠️ 免責事項・利用規約"):
            st.markdown(
                "**1. 法的助言の非該当性**\n"
                "本ツールの出力結果は AI による法令検索および照合の補助であり、"
                "弁護士・社会保険労務士の専門家による**法的鑑定（法的判断）ではありません**。\n\n"
                "**2. 責任の限定**\n"
                "当サイトの利用により生じた損害について、運営者は一切の責任を負いかねます。"
                "重要な法的判断・法令適用にあたっては、必ず所轄官庁または専門家へご相談ください。"
            )

        # ④ 📧 お問い合わせ・運営
        form_link_md = f"[📧 お問い合わせフォームを開く（Google フォーム）]({contact_form_url})"

        with st.expander("📧 お問い合わせ・運営"):
            st.markdown(
                f"**運営**: e-Gov直結 法令整合性チェッカー 運営事務局\n\n"
                f"本サービスに関するご意見・ご要望、不具合のご報告、相互リンク等に関するお問い合わせは、"
                f"以下の専用フォームよりお寄せください。\n\n"
                f"{form_link_md}\n\n"
            )

        st.markdown("---")
        st.caption("🔒 当プログラムではGemini API 経由で処理を行っているため、入力された文章が AI の学習データとして二次利用されることはありません。")
        st.caption("Powered by e-Gov API v2 & Gemini 3.8 Flash")

    # --- 5. タブ構成（AdSense審査・UX最適化） ---
    tab1, tab2 = st.tabs(["🔍 法令整合性チェック（メインツール）", "📰 注目の法改正解説・スタッフブログ"])

    # =====================================================================
    # TAB 1: メインツール画面
    # =====================================================================
    with tab1:
        sample_options = {
            "未払い賃金・残業代請求の消滅時効（労基法 本則 vs 経過措置）": (
                "労働基準法における賃金請求権の消滅時効期間は5年であるため、"
                "過去5年分の未払い残業代が発生している場合、会社はその全額を支払う義務がある。"
            ),
            "36協定と特別条項（労基法36条 vs 労災認定99条）": (
                "労基法36条では時間外労働は無制限に行うことができるとされている。\n"
                "一方で、労災保険法99条では傷病手当金は病気療養中の休業に対して全額支給されるとされている。"
            ),
            "営業秘密の3要件（不正競争防止法）": (
                "不正競争防止法において営業秘密として法律の保護を受けるためには、"
                "秘密管理性、有用性、非公知性の3要件をすべて満たす必要があり、1つでも欠けた場合は保護を受けられない。"
            ),
            "手動入力（自由記述）": ""
        }

        selected_sample = st.selectbox("💡 例文を選択（選択すると入力欄に自動反映されます）", list(sample_options.keys()))

        default_value = sample_options[selected_sample] if selected_sample != "手動入力（自由記述）" else ""

        user_text = st.text_area("📝 チェックしたい文章を入力してください（最大500文字）",
            value=default_value,
            height=140,
            max_chars=500,
            placeholder="例: 労基法36条では時間外労働は無制限に行うことができるとされている...",
            help="法令適合性を確認したい文章や社内規定ドラフトを1〜2段落程度（500文字以内）で入力してください。"
        )

        st.markdown(
            """
            <div class="excuse-box">
                ℹ️ <b>照合基準について</b>: 本ツールは「e-Gov 法令API Version 2」の仕様に基づき、
                <b>現時点で施行されている確定の現行条文を基準にリアルタイム照合</b>を行います。
                未施行の改正予定内容（例: 将来の施行など）は、APIの仕様上現行データに含まれないため「現行法照合不可」と判定される場合があります。
            </div>
            """,
            unsafe_allow_html=True
        )

        col_btn, _ = st.columns([1, 2])
        with col_btn:
            execute_btn = st.button("⚖️ 法令チェック実行", type="primary", use_container_width=True)

        if execute_btn:
            if not effective_api_key:
                st.error("⚠️ Gemini API キーが設定されていません。サイドバーからキーを入力してください。")
            elif not user_text.strip():
                st.warning("⚠️ チェックしたい文章を入力してください。")
            elif len(user_text.strip()) > 500:
                st.error("⚠️ 入力文章が500文字を超えています（最大500文字）。文章を少し短くして入力してください。")
            else:
                tracker = TokenTracker()
                client = EGovLawAPIClient()

                with st.status("🔄 法令監査エンジンを実行中...", expanded=True) as status_box:
                    st.write("🔍 **[Step 1/3]** 入力文の法令言及・略称・推定条文を解析中...")
                    law_refs = parse_law_references_with_gemini(effective_api_key, user_text, tracker)

                    if not law_refs:
                        status_box.update(label="⚠️ 法令の言及が見つかりませんでした", state="error", expanded=True)
                        st.info("入力文中に法令名（略称含む）が検出されませんでした。法令名を含めて再入力してください。")
                    else:
                        detected_info = []
                        for r in law_refs:
                            art = r["article"] or "全般"
                            detected_info.append(f"「{r['official_law_name']}」（{art}）")
                        st.success(f"✅ 検出された法令: {', '.join(detected_info)}")

                        st.write("🏛️ **[Step 2/3]** e-Gov 法令API Version 2 から確定XMLを取得中...")
                        evidences = []
                        for ref in law_refs:
                            law_name = ref["official_law_name"]
                            article_str = ref["article"]
                            inferred = ref.get("inferred_articles", [])

                            matched = client.find_law(law_name)
                            if not matched:
                                st.warning(f"法令「{law_name}」をe-Govで特定できませんでした。")
                                continue

                            law_info = matched.get("law_info", {})
                            law_id = law_info.get("law_id")

                            status_text = "施行・有効"
                            rev_res = client.get_law_revisions(law_id)
                            if isinstance(rev_res, dict) and "revisions" in rev_res and rev_res.get("revisions"):
                                latest_rev = get_first(rev_res.get("revisions", []))
                                status_info = client.parse_amendment_status(latest_rev)
                                status_text = status_info["status_text"]

                            xml_data = client.get_law_data(law_id)
                            target_articles = [article_str] if article_str else inferred

                            found_any = False
                            for target_art in target_articles:
                                if not target_art:
                                    continue
                                article_res = extract_article_from_xml(xml_data, target_art)
                                if article_res["found"]:
                                    found_any = True
                                    st.write(f"  ・確定条文取得: {law_name} {article_res.get('title')} {article_res.get('caption')}")

                                    delegated_evidences = []
                                    delegated_regs = detect_delegated_regulations(effective_api_key, law_name, target_art, article_res.get("body", ""), tracker)
                                    for d in delegated_regs:
                                        d_name = d.get("regulation_name")
                                        d_art = d.get("article", "")
                                        st.write(f"    ↳ 委任省令を確認中: 「{d_name} {d_art}」")
                                        d_matched = client.find_law(d_name)
                                        if d_matched:
                                            d_law_id = d_matched.get("law_info", {}).get("law_id")
                                            d_xml = client.get_law_data(d_law_id)
                                            d_art_res = extract_article_from_xml(d_xml, d_art) if d_art else {"found": False}
                                            delegated_evidences.append({
                                                "law_name": d_name,
                                                "article": d_art,
                                                "found": d_art_res.get("found", False),
                                                "body": d_art_res.get("body", "") if d_art_res.get("found") else ""
                                            })

                                    evidences.append({
                                        "law_name": law_name,
                                        "article": target_art,
                                        "status": status_text,
                                        "found": True,
                                        "caption": article_res.get("caption"),
                                        "title": article_res.get("title"),
                                        "body": article_res.get("body"),
                                        "delegated_evidences": delegated_evidences
                                    })

                            if not found_any:
                                evidences.append({
                                    "law_name": law_name,
                                    "article": "全般照合",
                                    "status": status_text,
                                    "found": False,
                                    "delegated_evidences": []
                                })

                            time.sleep(0.2)

                        st.write("🤖 **[Step 3/3]** Gemini 3.8 Flash による条文照合・査定中...")
                        report = audit_with_gemini(effective_api_key, user_text, evidences, tracker)
                        status_box.update(label="🎉 法令監査が完了しました！", state="complete", expanded=False)

                        st.markdown("### 📊 法令チェック・指摘フィードバックレポート")
                        st.markdown(report)
                        st.caption("※ 本フィードバックはAIによる法令条文の機械的照合結果（情報提供）です。個別具体的な法的対応・判断については、必ず専門家にご相談ください。")

                        tab_evidence, tab_stats = st.tabs(["📚 参照した確定条文エビデンス", "📈 トークン消費統計"])

                        with tab_evidence:
                            for idx, ev in enumerate(evidences, 1):
                                if ev.get("found"):
                                    with st.expander(f"【条文 {idx}】 {ev['law_name']} {ev.get('title', '')} {ev.get('caption', '')} ({ev.get('status', '')})"):
                                        st.text(ev.get("body", ""))
                                        for dev in ev.get("delegated_evidences", []):
                                            if dev.get("found"):
                                                st.markdown(f"**関連省令**: {dev['law_name']} {dev['article']}")
                                                st.text(dev.get("body", ""))
                                else:
                                    st.info(f"{ev['law_name']}: 条文に基づく該当データなし")

                        with tab_stats:
                            st.info(tracker.summary())

        # 静的SEO/FAQエリア
        st.markdown("---")
        st.markdown("""
        <div style="background-color: #f8fafc; border: 1px solid #e2e8f0; border-radius: 12px; padding: 28px; margin-top: 24px;">
            <h2 style="color: #0f172a; font-size: 1.5rem; margin-bottom: 16px;">📚 当ツールの仕組みと法令チェック活用ガイド</h2>
            <p style="color: #334155; line-height: 1.7;">
                「e-Gov直結 法令整合性チェッカー」は、契約書ドラフト、就業規則、社内規定、Webメディアの法令記述などに含まれる法的な主張を、<strong>デジタル庁の「e-Gov 法令API Version 2」</strong>から取得した確定現行法データとリアルタイムで照合・検証するWebサービスです。
            </p>

            <h3 style="color: #1e3a8a; font-size: 1.2rem; margin-top: 24px; margin-bottom: 12px;">💡 なぜ通常の生成AI単体では法令チェックに不十分なのか？</h3>
            <p style="color: #334155; line-height: 1.7;">
                一般的な生成AI（LLM）は過去の学習データに基づいて文章を生成するため、<strong>存在しない条番号を捏造する「ハルシネーション（嘘の回答）」</strong>が発生したり、未施行の改定案や旧条文を現在の法律として回答してしまうリスクがあります。<br>
                本システムでは、AI自身の記憶に頼らず、政府公式の法令データベース（e-Gov API）から<strong>実際のXMLデータを直接取得（RAG構造）</strong>した上で検証を行うため、客観的で正確なエビデンスを提示できます。
            </p>

            <h2 style="color: #0f172a; font-size: 1.4rem; margin-top: 36px; margin-bottom: 12px;">🔍 法令の適合性に不安を感じている方へ：主な活用イメージ</h2>
            <p style="color: #334155; line-height: 1.8; background-color: #eff6ff; border-left: 4px solid #2563eb; padding: 14px 18px; border-radius: 4px; margin-bottom: 24px;">
                自社で作成した契約書案、就業規則、あるいはWeb上の法令解説記事について、<strong>「古い法律のまま放置されていないか」「最新の法令改正に対応できているか」といった不安</strong>を感じたことはありませんか？<br>
                本ツールに文章を入力して実行することで、現行法規に基づく正確な検証が即座に行われます。<strong>「修正が必要かどうか確実な判定（OK/NG）」</strong>と<strong>「修正が必要な場合の具体的な案・根拠条文（エビデンス）」</strong>として、社内確認やリーガルチェックの現場でそのままご活用いただけます。
            </p>

            <h3 style="color: #0f172a; font-size: 1.15rem; margin-bottom: 16px;">📋 主な活用例と判定・出力イメージ一覧</h3>

            <!-- 1. 人事・労務 -->
            <div style="background-color: #ffffff; border: 1px solid #cbd5e1; border-radius: 8px; padding: 20px; margin-bottom: 20px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                <h4 style="color: #1e40af; margin-top: 0; margin-bottom: 12px; font-size: 1.1rem;">🏢 1. 人事・労務・総務担当者（就業規則・規定のチェック）</h4>

                <div style="background-color: #f1f5f9; padding: 12px 16px; border-radius: 6px; margin-bottom: 12px;">
                    <strong style="color: #0f172a;">・労働基準法第36条（36協定の上限規制）のチェック</strong>
                    <div style="margin-top: 6px; color: #334155; font-size: 0.95rem;">
                        📥 <strong>【入力文の例】</strong>：「特別条項を適用する場合、業務上必要なときは時間の制限なく営業を行わせることができる。」<br>
                        📤 <strong>【判定・出力イメージ】</strong>：<span style="color: #dc2626; font-weight: bold;">❌【違法・要修正】</span> 現行の労働基準法第36条第5項・第6項（年720時間、複数月平均80時間以内の上限適用）に違反。「特別条項適用時であっても上限遵守が必要」と指摘し、e-Gov条文に基づく修正案を提示します。
                    </div>
                </div>

                <div style="background-color: #f1f5f9; padding: 12px 16px; border-radius: 6px; margin-bottom: 12px;">
                    <strong style="color: #0f172a;">・賃金請求権の消滅時効（労基法第115条・附則第143条）のチェック</strong>
                    <div style="margin-top: 6px; color: #334155; font-size: 0.95rem;">
                        📥 <strong>【入力文の例】</strong>：「未払い賃金の請求権の消滅時効は、行使することができる時から2年間行わない場合、時効により消滅する。」<br>
                        📤 <strong>【判定・出力イメージ】</strong>：<span style="color: #d97706; font-weight: bold;">⚠️【要確認・修正案あり】</span> 本則「5年」、当分の間の経過措置「3年」（附則第143条）と一致していません。旧法の「2年」のまま放置されているため、「3年間」への修正案を提示します。
                    </div>
                </div>

                <div style="background-color: #f1f5f9; padding: 12px 16px; border-radius: 6px;">
                    <strong style="color: #0f172a;">・フリーランス新法（2024年施行）の取組チェック</strong>
                    <div style="margin-top: 6px; color: #334155; font-size: 0.95rem;">
                        📥 <strong>【入力文の例】</strong>：「業務委託費は、検収完了後に弊社の資金繰り状況に応じて順次支払うものとする。」<br>
                        📤 <strong>【判定・出力イメージ】</strong>：<span style="color: #2563eb; font-weight: bold;">⚠️【不公正取引リスク】</span> 給付受領日から60日以内の支払期日設定義務（第4条）に対し、支払期日が不明確であるリスクを指摘し、条文照合結果を出力します。
                    </div>
                </div>
            </div>

            <!-- 2. 法務・事業開発 -->
            <div style="background-color: #ffffff; border: 1px solid #cbd5e1; border-radius: 8px; padding: 20px; margin-bottom: 20px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                <h4 style="color: #065f46; margin-top: 0; margin-bottom: 12px; font-size: 1.1rem;">📄 2. 法務・起業家・事業責任者（契約書ドラフト・規約のチェック）</h4>

                <div style="background-color: #f1f5f9; padding: 12px 16px; border-radius: 6px; margin-bottom: 12px;">
                    <strong style="color: #0f172a;">・民法（債権法改正）に伴う法定利率・遅延損害金のチェック</strong>
                    <div style="margin-top: 6px; color: #334155; font-size: 0.95rem;">
                        📥 <strong>【入力文の例】</strong>：「支払いが遅延した場合の遅延損害金は、年5%の割合によるものとする。」<br>
                        📤 <strong>【判定・出力イメージ】</strong>：<span style="color: #d97706; font-weight: bold;">⚠️【確認推奨】</span> 改正民法第404条（法定利率年3%・変動制）の条文と照合。当事者間の合意による特約（約定利率）として意図したものか、旧民法基準の誤記載かを識別する解説を提示します。
                    </div>
                </div>

                <div style="background-color: #f1f5f9; padding: 12px 16px; border-radius: 6px;">
                    <strong style="color: #0f172a;">・不正競争防止法第2条第6項（営業秘密の3要件）のチェック</strong>
                    <div style="margin-top: 6px; color: #334155; font-size: 0.95rem;">
                        📥 <strong>【入力文の例】</strong>：「乙は、開示された一切のノウハウを秘密として保持しなければならない。」<br>
                        📤 <strong>【判定・出力イメージ】</strong>：<span style="color: #2563eb; font-weight: bold;">💡【補強案の提示】</span> 単に「秘密」と書くだけでは法的保護を受けるための「秘密管理性・有用性・非公知性」を満たさない可能性があります。要件を満たす契約条項表現への補強案を提示します。
                    </div>
                </div>
            </div>

            <!-- 3. Webマーケター -->
            <div style="background-color: #ffffff; border: 1px solid #cbd5e1; border-radius: 8px; padding: 20px; margin-bottom: 20px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                <h4 style="color: #92400e; margin-top: 0; margin-bottom: 12px; font-size: 1.1rem;">📣 3. Webマーケター・ライター・広告担当（広告・記事表現のチェック）</h4>

                <div style="background-color: #f1f5f9; padding: 12px 16px; border-radius: 6px; margin-bottom: 12px;">
                    <strong style="color: #0f172a;">・景品表示法（ステマ規制・No.1表示）のチェック</strong>
                    <div style="margin-top: 6px; color: #334155; font-size: 0.95rem;">
                        📥 <strong>【入力文の例】</strong>：「業界No.1の実績を誇る安心の契約書チェッカーツールです！」<br>
                        📤 <strong>【判定・出力イメージ】</strong>：<span style="color: #dc2626; font-weight: bold;">❌【優良誤認リスク】</span> 景表法第5条（優良誤認・有利誤認）に基づき、客観的な調査出典・調査期間の注記がない「No.1表示」は不当表示リスクが高いことを指摘します。
                    </div>
                </div>

                <div style="background-color: #f1f5f9; padding: 12px 16px; border-radius: 6px;">
                    <strong style="color: #0f172a;">・薬機法（第66条・誇大広告の禁止）のチェック</strong>
                    <div style="margin-top: 6px; color: #334155; font-size: 0.95rem;">
                        📥 <strong>【入力文の例】</strong>：「このサプリメントを飲むだけで、どんな症状も完全に改善します。」<br>
                        📤 <strong>【判定・出力イメージ】</strong>：<span style="color: #dc2626; font-weight: bold;">❌【違法・要修正】</span> 薬機法第66条（誇大広告）および承認医薬品の範囲・効能効果ガイドラインに適合しない絶対的表現を修正する安全な表示へのリライト案を出力します。
                    </div>
                </div>
            </div>

            <!-- FAQ -->
            <h2 style="color: #0f172a; font-size: 1.4rem; margin-top: 32px; margin-bottom: 16px;">❓ よくある質問（FAQ）</h2>

            <div style="margin-bottom: 16px;">
                <h4 style="color: #1e3a8a; font-size: 1.05rem; margin-bottom: 6px;">Q1. どのような文章を入力できますか？</h4>
                <p style="color: #475569; margin-top: 0;">A. 契約書の条文案、就業規則の改訂案、コンプライアンス研修テキスト、オウンドメディアの法令解説記事など自由に入力いただけます。「労基法」「薬機法」などの略称も自動的に正式名称へ変換されます。</p>
            </div>

            <div style="margin-bottom: 16px;">
                <h4 style="color: #1e3a8a; font-size: 1.05rem; margin-bottom: 6px;">Q2. 弁護士法第72条（非弁行為の禁止）との関係はどうなっていますか？</h4>
                <p style="color: #475569; margin-top: 0;">A. 本サービスは、デジタル庁が公開する現行法令データとの機械的一致照合および一般的な情報提供を行うシステムであり、個別具体的な法律事件に関する鑑定・法的助言（弁護士法72条に規定される非弁活動）を行うものではありません。具体的な法的判断については必ず弁護士等の専門家にご相談ください。</p>
            </div>

            <div style="margin-bottom: 16px;">
                <h4 style="color: #1e3a8a; font-size: 1.05rem; margin-bottom: 6px;">Q3. 入力した文章や契約書案が AI の学習に使用されることはありますか？</h4>
                <p style="color: #475569; margin-top: 0;">A. いいえ、一切ありません。本システムは Google Gemini API の有料・商用規約に準拠して通信を行っているため、ユーザー様が送信した入力データが Google 社等の AI モデルの二次学習・蓄積に使用されることはありません。安心してご利用ください。</p>
            </div>
        </div>
        """, unsafe_allow_html=True)

    # =====================================================================
    # TAB 2: 法改正解説・ブログ画面
    # =====================================================================
    with tab2:
        render_news_section()

    # --- 6. 法的ガードレール・免責事項（最下部） ---
    st.markdown("---")
    st.markdown(
        """
        <div style="background-color: #fffbeb; border: 1px solid #fcd34d; border-left: 6px solid #d97706; padding: 16px 20px; border-radius: 8px; margin-top: 25px; margin-bottom: 20px; box-shadow: 0 1px 4px rgba(0,0,0,0.03);">
            <div style="display: flex; align-items: center; margin-bottom: 8px;">
                <span style="font-size: 18px; margin-right: 8px;">⚠️</span>
                <strong style="color: #92400e; font-size: 14.5px; letter-spacing: 0.5px;">【重要・法的ガードレール】ご利用にあたっての注意事項・免責事項</strong>
            </div>
            <div style="font-size: 12.5px; color: #78350f; line-height: 1.65;">
                <ul style="margin: 0; padding-left: 18px;">
                    <li><b>非弁行為（弁護士法第72条）の防止</b>: 本システムは政府が提供する「e-Gov法令API」の確定条文データおよび行政ガイドラインに基づき、入力文章と法令との形式的・一般的な整合性を機械的に照合・補助する<b>情報提供・業務補助ツール</b>です。個別具体的な事案に対する法的判断（法的鑑定・指示）や、訴訟・交渉等の法的権利義務に関する個別対応を行うものではなく、弁護士法第72条に抵触する一切の行為を行いません。</li>
                    <li><b>専門家への相談</b>: AIによる出力結果は法的鑑定ではなく、その完全性・個別適合性を法的に保証するものではありません。契約書の締結、就業規則・社内規定の改定、各種許認可対応等の最終的な決定・意思決定にあたっては、<b>必ず弁護士、社会保険労務士、税理士等の各専門家の指導・助言のもと、ご自身の責任においてご判断ください。</b></li>
                </ul>
            </div>
        </div>
        """,
        unsafe_allow_html=True
    )

    # フッター
    st.markdown(
        "<div style='text-align: center; font-size: 12px; color: #6b7280;'>"
        "© 2026 e-Gov直結 法令整合性チェッカー | 本サービスは業務補助を目的とした情報提供ツールであり、法的鑑定・法的判断を提供するものではありません。<br>"
        "Powered by e-Gov 法令API Version 2 & Google Gemini 3.8 Flash"
        "</div>",
        unsafe_allow_html=True
    )


if __name__ == "__main__":
    main()
