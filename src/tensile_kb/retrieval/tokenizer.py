"""Keep identifiers atomic before segmenting adjacent Chinese text."""

import re

_CJK = r"[\u3400-\u9fff]+"
_TERMS = re.compile(
    r"(?:https?://(?:dx\.)?doi\.org/)?(?P<doi>10\.\d{4,9}/(?:[^\s,;()\]?#，。；\u3400-\u9fff]|\([^\s()?#，。；\u3400-\u9fff]+\))+)|"
    r"(?<![a-z0-9])(?P<prefix>gb/t|iso|astm)\s*(?P<number>[a-z]?\d+(?:[./-][a-z0-9]+)*)|"
    rf"(?P<cjk>{_CJK})|[a-z0-9]+(?:[-/.][a-z0-9]+)*",
    re.IGNORECASE,
)


def tokenizer_version(backend):
    if backend == "builtin":
        return "2"
    if backend == "jieba":
        import jieba

        return "2:" + jieba.__version__
    raise ValueError("unknown tokenizer backend")


def tokenize(text, tokenizer_backend="builtin"):
    tokenizer_version(tokenizer_backend)
    tokens = []
    for m in _TERMS.finditer(text.lower()):
        if m["prefix"]:
            tokens.append(f"{m['prefix']}-{m['number']}")
        elif span := m["cjk"]:
            if tokenizer_backend == "jieba":
                import jieba

                tokens.extend(jieba.cut(span))
            else:
                tokens.extend(span)
                tokens.extend(span[i : i + 2] for i in range(len(span) - 1))
        elif m["doi"]:
            tokens.append(m["doi"].rstrip(".,;:]"))
        else:
            tokens.append(m[0].rstrip(".,;):]"))
    return tokens
