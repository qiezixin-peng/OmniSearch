import re

from omnisearch.domain.enums import SourceCategory


class HeuristicQueryAnalyzer:
    """Deterministic fallback used when no model gateway is configured."""

    _technical_terms = {
        "水印": "watermark",
        "音频": "audio",
        "音乐": "music",
        "检测": "detection",
        "定位": "localization",
        "开源": "open source",
        "项目": "project",
        "论文": "paper",
        "算法": "algorithm",
        "技术": "technology",
        "原理": "mechanism",
        "隐藏": "hidden",
        "生成": "generation",
        "人工智能": "artificial intelligence",
    }

    _owner_repo_re = re.compile(
        r"(?<![A-Za-z0-9_./:-])[A-Za-z][A-Za-z0-9_.-]{1,38}/"
        r"[A-Za-z][A-Za-z0-9_.-]{1,100}(?![A-Za-z0-9_./-])"
    )
    _non_repo_slash_pairs = frozenset(
        {"and/or", "n/a", "w/o", "ac/dc", "ci/cd", "i/o", "ui/ux", "km/h", "gb/tb"}
    )
    _code_keyword_re = re.compile(
        r"\b(?:"
        r"python|pytest|pypi|pip|uv|ruff|pyproject|pydantic|fastapi|django|flask|sqlalchemy|"
        r"asyncio|typescript|javascript|nodejs|npm|pnpm|yarn|bun|golang|rust|rustc|cargo|"
        r"crates|java|kotlin|swiftui|xcode|csharp|dotnet|cpp|cmake|docker|dockerfile|"
        r"kubernetes|k8s|helm|cli|sdk|api|graphql|grpc|mcp|react|nextjs|vue|svelte|vite|"
        r"webpack|git|gitlab|bitbucket|stacktrace|traceback|segfault|bugfix"
        r")\b"
    )
    _code_phrase_terms = (
        "node.js",
        "next.js",
        "c++",
        "crates.io",
        "pull request",
        "rest api",
        "npm package",
        "python package",
        "开源",
        "代码",
        "源码",
        "代码库",
        "模型仓库",
        "第三方库",
        "命令行",
        "脚本",
        "报错",
        "异常栈",
        "编译",
        "依赖包",
        "安装包",
    )
    _explicit_academic_re = re.compile(
        r"\b(?:"
        r"arxiv|doi|crossref|openalex|pubmed|preprint|preprints|paper|papers|journal|journals|"
        r"citation|citations|peer-reviewed|proceedings|neurips|icml|iclr|cvpr|acl|emnlp|"
        r"ieee|acm|dissertation|thesis"
        r")\b"
        r"|\b10\.\d{4,9}/\S+"
        r"|\b\d{4}\.\d{4,5}(?:v\d+)?\b"
    )
    _explicit_academic_zh_terms = ("论文", "预印本", "文献", "期刊", "学术", "综述")
    _shopping_re = re.compile(
        r"\b(?:price|pricing|buy|purchase|coupon|discount|deal|deals|shop|shopping|store|"
        r"retail|amazon|ebay|taobao|tmall)\b"
    )
    _shopping_terms = (
        "价格",
        "多少钱",
        "购买",
        "优惠",
        "旗舰店",
        "自营",
        "京东",
        "淘宝",
        "天猫",
        "拼多多",
        "报价",
        "促销",
        "下单",
        "性价比",
        "推荐",
        "jd.com",
    )
    _broad_academic_re = re.compile(
        r"\b(?:research|algorithm|algorithms|watermark|watermarking|biomedical|clinical|"
        r"pathology|genomics|theorem|ablation|literature|meta-analysis|neural|transformer|"
        r"diffusion)\b"
    )
    _broad_academic_zh_terms = (
        "水印",
        "算法",
        "研究",
        "科研",
        "生物医学",
        "临床",
        "定理",
        "消融",
        "实验结果",
    )

    def detect_language(self, text: str) -> str:
        if re.search(r"[\u4e00-\u9fff]", text):
            return "zh"
        if re.search(r"[\u3040-\u30ff]", text):
            return "ja"
        return "en"

    def categories(self, text: str) -> set[SourceCategory]:
        lowered = text.lower()
        categories = {SourceCategory.WEB}
        if any(
            term in lowered
            for term in (
                "github",
                "hugging face",
                "huggingface",
                "model card",
                "开源",
                "代码",
                "模型仓库",
                "repository",
                "source code",
            )
        ):
            categories.add(SourceCategory.CODE)
        if any(
            term in lowered
            for term in (
                "水印",
                "检测",
                "定位",
                "论文",
                "研究",
                "算法",
                "学术",
                "watermark",
                "detection",
                "localization",
                "paper",
                "research",
                "algorithm",
                "biomedical",
                "clinical",
                "医学",
                "生物医学",
            )
        ):
            categories.add(SourceCategory.ACADEMIC)
        if any(
            term in lowered
            for term in (
                "社区",
                "讨论",
                "经验",
                "舆情",
                "社交平台",
                "reddit",
                "forum",
                "twitter",
                "bluesky",
                "hacker news",
                "x.com",
                "x 平台",
            )
        ):
            categories.add(SourceCategory.COMMUNITY)
        if any(term in lowered for term in ("专利", "patent")):
            categories.add(SourceCategory.PATENT)
        return categories

    def needs_code_sources(self, text: str) -> bool:
        if SourceCategory.CODE in self.categories(text):
            return True
        stripped = re.sub(r"(?:https?://\S+|site:\S+)", " ", text, flags=re.IGNORECASE)
        for match in self._owner_repo_re.finditer(stripped):
            if match.group(0).lower() not in self._non_repo_slash_pairs:
                return True
        lowered = stripped.lower()
        return bool(self._code_keyword_re.search(lowered)) or any(
            term in lowered for term in self._code_phrase_terms
        )

    def needs_academic_sources(self, text: str) -> bool:
        lowered = text.lower()
        if self._explicit_academic_re.search(lowered) or any(
            term in lowered for term in self._explicit_academic_zh_terms
        ):
            return True
        if self._shopping_re.search(lowered) or any(
            term in lowered for term in self._shopping_terms
        ):
            return False
        return bool(self._broad_academic_re.search(lowered)) or any(
            term in lowered for term in self._broad_academic_zh_terms
        )

    def english_expansion(self, text: str) -> str | None:
        if self.detect_language(text) == "en":
            return text
        entities = re.findall(r"[A-Za-z][A-Za-z0-9._+-]*(?:\s+[A-Za-z0-9._+-]+)*", text)
        terms = [english for original, english in self._technical_terms.items() if original in text]
        combined = list(dict.fromkeys([*entities, *terms]))
        return " ".join(combined) if combined else None
