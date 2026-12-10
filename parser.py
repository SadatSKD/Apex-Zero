"""Deterministic parser for the desk's controlled English (Rule Language 1.7).

parse_condition(text) -> condition tree, or raises Fail when anything is not
understood (the caller then falls back to the LLM).

Pipeline: prep() rewrites the sentence into a token-friendly form (quoting
lists, replacing outcomes with separators), tokenize() yields words and
separators, P recursively parses the boolean structure, and resolve_atom()
maps one leaf phrase onto a fact/op/value triple.
"""
import re
from features import FEATS


class Fail(Exception):
    """Raised whenever the text is outside the deterministic grammar."""


# Number words used by "three things come together" style enumerations.
NUMWORDS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8}
# Rail words as spoken -> rail enum values.
ENUM_RAILS = {"npsb": "NPSB", "beftn": "BEFTN", "rtgs": "RTGS", "internal": "INTERNAL"}
# Segment phrases -> segment enum values. Ordered: "expat famil" first so the
# shorter "family" forms are matched before more generic words.
SEGMENTS = [("expat famil", "EXPAT_FAMILY"), ("elderly", "ELDERLY"), ("student", "STUDENT"),
            ("salaried", "SALARIED"), ("business", "BUSINESS"), ("general", "GENERAL")]
# Event-kind phrases -> event.type values ("mfs cash-out" must precede "cash-out").
TYPES = [("mfs cash-out", "MFS_CASHOUT"), ("cash-out", "MFS_CASHOUT"), ("card payment", "CARD_TXN"),
         ("bill payment", "BILL_PAY"), ("transfer", "TRANSFER")]

# Matches the reason phrase itself (the action words are stripped as outcomes).
REASON = r"(?:an?\s+)?(?:account takeover|mule activity|social engineering scam|card testing|dormant reactivation)"
# Phrases that belong to the action/outcome part, not the condition. They are
# replaced by a separator so the condition parser never sees them.
OUTCOME_PATS = [
    r"(?:then\s+)?(?:approve|hold|decline)\s+it(?:\s+for\s+the\s+analysts)?(?:\s+for\s+review)?",
    r"(?:as|with)\s+" + REASON,
    r"with\s+no\s+fraud\s+reason",
    r"freeze\s+the\s+account",
    r"(?:don't|do\s+not|dont)\s+check\s+any\s+further\s+rules",
    r"keep\s+checking\s+the\s+rest",
    r"once\s+(?:that|this|it)\s+(?:matches|happens|is\s+true)",
]


# ---------------------------------------------------------------- preprocessing
def prep(text):
    """Normalize the sentence and protect quoted strings/lists.

    Quoted strings become placeholders q0, q1, ... kept in `quotes`;
    "one of ..."/"contains any of ..." enumerations collapse into single
    tokens whose indices are kept in `lists`. Everything is lowercased.
    """
    # Normalize curly apostrophes to straight ones.
    t = text.replace("’", "'").replace("‘", "'").replace("৳", " ")
    # "50,000" / "50 000" style separators inside numbers (the desk never writes them, a cunning sender might).
    t = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", t)
    t = re.sub(r"(?<=\d) (?=\d{3}(?!\d))", "", t)
    quotes = []

    def q(m):
        """Replace one quoted string with a placeholder token."""
        quotes.append(m.group(1))
        return f" q{len(quotes) - 1} "

    # Both straight and smart double quotes delimit a quoted value.
    t = re.sub(r'["“”]([^"“”]*)["“”]', q, t)
    t = t.lower()
    lists = []

    def lst(kind):
        """Collapse a matched qN-list into a single '<kind>_lN' token."""
        def f(m):
            # Placeholder indices referenced by the matched list.
            idx = [int(x) for x in re.findall(r"q(\d+)", m.group(1))]
            lists.append(idx)
            return f" {kind}_l{len(lists) - 1} "
        return f

    # A list of quoted placeholders separated by commas and/or "and"/"or".
    qlist = r"(q\d+(?:\s*(?:,|and|or)\s*q\d+)*)"
    # "contains any of these, ignoring case: ..." -> containsany_lN
    t = re.sub(r"contains\s+any\s+of\s+these(?:\s*,\s*ignoring\s+case)?\s*:?\s*" + qlist, lst("containsany"), t)
    # "none of these ..." -> notin_lN, "one of these ..." -> in_lN
    t = re.sub(r"(?:is\s+)?none\s+of\s+(?:these\s*:?\s*)?" + qlist, lst("notin"), t)
    t = re.sub(r"(?:is\s+)?one\s+of\s+(?:these\s*:?\s*)?" + qlist, lst("in"), t)
    # Empty-list phrasings collapse to fixed tokens with a known truth value.
    t = re.sub(r"(?:is\s+)?none\s+of\s+an\s+empty\s+list\s+of\s+values(?:\s*,\s*which\s+is\s+always\s+true)?", " notin_empty ", t)
    t = re.sub(r"(?:is\s+)?one\s+of\s+an\s+empty\s+list\s+of\s+values(?:\s*,\s*which\s+is\s+never\s+true)?", " in_empty ", t)
    t = re.sub(r"contains\s+any\s+of\s+an\s+empty\s+list(?:\s+of\s+\w+)?(?:\s*,\s*which\s+is\s+never\s+true)?", " containsany_empty ", t)
    # the four kinds of outgoing payments
    # "outgoing payments" (plus any parenthetical list) -> a single outpay token.
    t = re.sub(r"outgoing\s+payments?\s*(?:\([^)]*\))?", " outpay ", t)
    # Remove any leftover "(a transfer, ...)" parenthetical enumeration.
    t = re.sub(r"\((?:an?\s+)?transfers?,[^)]*\)", " ", t)
    # Conversational filler that adds no condition.
    t = re.sub(r"on\s+top\s+of\s+(?:both\s+of\s+|all\s+of\s+)?(?:those|these)(?:\s+(?:two|three|four))?", " ", t)
    # Currency words never change the numeric value.
    t = re.sub(r"\btaka\b|\bbdt\b|\btk\b", " ", t)
    # "not counting this one" / "excluding the current event" / "this one does not count" -> excthis marker
    # (kept, not dropped: it must be checked against the keyword that gets chosen).
    t = re.sub(r",?\s*(?:not\s+(?:counting|including)|excluding|without\s+(?:counting|including))\s+(?:this|the\s+current)(?:\s+(?:one|transfer|payment|event|cash-out))?\s*,?", " excthis ", t)
    t = re.sub(r",?\s*(?:this|the\s+current)(?:\s+(?:one|transfer|payment|event|cash-out))?\s+(?:does\s+not|doesn't|is\s+not|isn't)\s+(?:count|counted|included)\s*,?", " excthis ", t)
    # Combined nouns become single tokens the atom resolver knows.
    t = re.sub(r"transfers?\s+(?:and|or)\s+(?:mfs\s+)?cash-outs?", " transfers_cashouts ", t)
    t = re.sub(r"(?:transfers?\s+(?:and|or)\s+logins?|logins?\s+(?:and|or)\s+transfers?)", " transfers_logins ", t)
    # "including this one" -> incthis (affects inclusive window features).
    t = re.sub(r",?\s*(?:counting|including)\s+(?:this|the\s+current)(?:\s+(?:one|transfer|payment|event|cash-out))?\s*,?", " incthis ", t)
    # "missing or null" -> a single is_missing marker.
    t = re.sub(r"(?:is\s+)?missing\s+or\s+null", " ismissing ", t)
    # Strip the outcome/action clauses: they are parsed separately.
    for pat in OUTCOME_PATS:
        t = re.sub(pat, " ¦ ", t)
    # Sentence-ending periods also act as soft separators.
    t = re.sub(r"\.(?=\s|$)", " ¦ ", t)
    return t, quotes, lists


# One token = separator, sentence boundary, or a run of non-space characters.
TOK = re.compile(r"[,;:]|¦|[^\s,;:¦]+")


def tokenize(t):
    """Split prepped text into tokens and clean separator/filler noise."""
    toks = TOK.findall(t)
    out = []
    for x in toks:
        if x == "¦":
            out.append(";")  # sentence boundary acts like a soft separator; cleaned below
        else:
            out.append(x)
    # clean: drop leading/trailing separators and fillers
    LEAD = {",", ";", ":", "and", "then", "if", "when", "whenever", "where", "that", "so", "also", "but", "which"}
    while out and out[0] in LEAD:
        out.pop(0)
    while out and out[-1] in {",", ";", ":", "and", "then", "or", "but"}:
        out.pop()
    # collapse repeated separators (e.g. ";;" or ",;")
    res = []
    for x in out:
        if x in {",", ";"} and res and res[-1] in {",", ";"}:
            continue
        res.append(x)
    return res


# ---------------------------------------------------------------- structure
class P:
    """Recursive-descent parser over the token list.

    Grammar roughly:
      seq   := item (sep item)*                       -> all/any
      item  := "both" item "and" item
             | "either" item ("or" item)+
             | "it is not the case that" item
             | ("all"/"any" ... "of these") ":" seq
             | "<N> things ..." ":" seq
             | atom
      atom  := words up to the next separator -> resolve_atom()
    """

    def __init__(self, toks, ctx):
        # t: tokens, i: cursor, ctx: {"quotes", "lists", "salvage", ...}
        self.t, self.i, self.ctx = toks, 0, ctx

    def peek(self, k=0):
        """Look ahead k tokens without consuming; None past the end."""
        return self.t[self.i + k] if self.i + k < len(self.t) else None

    def starts(self, *words):
        """True if the upcoming tokens are exactly `words`."""
        return self.t[self.i:self.i + len(words)] == list(words)

    def sep(self):
        """Peek a separator run. -> (kind, new_i) kind in and/or/comma or None"""
        j = self.i
        saw_comma = False
        # Skip any run of commas/semicolons first.
        while j < len(self.t) and self.t[j] in {",", ";"}:
            saw_comma = True
            j += 1
        if j < len(self.t) and self.t[j] in {"and", "or"}:
            w = self.t[j]
            # "X or more/less" is a comparison, not a boolean separator.
            if w == "or" and j + 1 < len(self.t) and self.t[j + 1] in {"more", "less"}:
                return None
            # "and"/"or" followed by nothing is malformed
            return (w, j + 1)
        if saw_comma and j < len(self.t):
            return ("comma", j)
        return None

    def seq(self, forced=None):
        """Parse a separator-separated sequence of items into all/any.

        `forced` ("and"/"or") is used when an explicit prefix like
        "all of these:" already declared the connective.
        """
        items = [self.item()]
        kinds = set()
        while True:
            r = self.sep()
            if not r:
                break
            kind, nj = r
            self.i = nj
            # A bare comma carries no connective; ignore it for kind detection.
            if kind != "comma":
                kinds.add(kind)
            items.append(self.item())
        if len(items) == 1:
            return items[0]
        if forced:
            kind = forced
        else:
            # Mixing "and" and "or" at one level is ambiguous -> reject.
            if len(kinds) > 1:
                raise Fail("mixed and/or")
            kind = "or" if kinds == {"or"} else "and"
        return {"all" if kind == "and" else "any": items}

    def item(self):
        """Parse one structural item: a prefix form or a leaf atom."""
        if self.i >= len(self.t):
            raise Fail("unexpected end")
        if self.starts("both"):
            # "both A and B" -> exactly two children (nested for >2).
            self.i += 1
            a = self.item()
            r = self.sep()
            if not r or r[0] != "and":
                raise Fail("both without and")
            self.i = r[1]
            b = self.item()
            return {"all": [a, b]}
        if self.starts("either"):
            # "either A, B, or C" -> any() over at least two children.
            self.i += 1
            items = [self.item()]
            while True:
                r = self.sep()
                if r and ";" in self.t[self.i:r[1]]:
                    # A semicolon closes the group: it belongs to an enclosing "all/any of these" list.
                    break
                if r and r[0] == "or":
                    self.i = r[1]
                    items.append(self.item())
                elif r and r[0] == "comma" and self._more_or():
                    # A comma belongs to the "either" list only if an "or"
                    # still follows before any "and".
                    self.i = r[1]
                    items.append(self.item())
                else:
                    break
            if len(items) < 2:
                raise Fail("either without or")
            return {"any": items}
        if self.starts("it", "is", "not", "the", "case", "that"):
            # Whole-group negation: "it is not the case that ...".
            self.i += 6
            return {"not": self.item()}
        # Explicit group prefixes, each mapping to its connective.
        for words, kind in ((("all", "of", "these"), "and"), (("every", "one", "of", "these"), "and"),
                            (("any", "one", "of", "these"), "or"), (("at", "least", "one", "of", "these"), "or"),
                            (("any", "of", "these"), "or"), (("all", "of", "the", "following"), "and"),
                            (("any", "of", "the", "following"), "or")):
            if self.starts(*words):
                self.i += len(words)
                # Optional ":" or "," after the prefix.
                if self.peek() in {":", ","}:
                    self.i += 1
                return self.seq(kind)
        # "three things come together: ..." style enumeration (always AND).
        if self.peek() in NUMWORDS or (self.peek() and self.peek().isdigit() and self.peek(1) == "things"):
            if self.peek(1) == "things":
                # Skip the lead-in words up to the colon.
                while self.peek() not in {":", None}:
                    self.i += 1
                if self.peek() == ":":
                    self.i += 1
                return self.seq("and")
        return self.atom()

    def _more_or(self):
        """True if the upcoming comma-separated run reaches an "or" first.

        Used to decide whether a comma continues an "either" list.
        """
        # comma followed (later) by an 'or' before any 'and' -> part of the either list
        j = self.i + 1
        depth_limit = len(self.t)
        while j < depth_limit:
            if self.t[j] == "or" and not (j + 1 < depth_limit and self.t[j + 1] in {"more", "less"}):
                return True
            if self.t[j] == "and":
                return False
            j += 1
        return False

    def atom(self):
        """Collect raw words of one leaf and resolve them to fact/op/value."""
        j = self.i
        while j < len(self.t):
            x = self.t[j]
            # Comma/semicolon or a real "and" ends the atom.
            if x in {",", ";", "and"}:
                break
            # "or" ends it too, except in "or more"/"or less" comparisons.
            if x == "or" and not (j + 1 < len(self.t) and self.t[j + 1] in {"more", "less"}):
                break
            j += 1
        words = self.t[self.i:j]
        if not words:
            raise Fail("empty atom")
        self.i = j
        try:
            return resolve_atom(" ".join(words), self.ctx)
        except Fail:
            if self.ctx.get("salvage"):
                # Salvage mode: keep an unreadable clause as an undefined fact
                # so the rest of the rule still compiles.
                txt = " ".join(words)
                self.ctx.setdefault("unparsed", []).append(txt)
                if re.search(r"\bismissing\b|\bis missing\b", txt):
                    return {"fact": "x.unparsed", "op": "is_missing", "value": None}
                return {"fact": "x.unparsed", "op": "eq", "value": "\x00unparsed"}
            raise


# ---------------------------------------------------------------- atoms
def has(a, *pats):
    """True if any of the regex patterns appears in the atom text."""
    return any(re.search(p, a) for p in pats)


# Comparator phrases -> (operator). Ordered from most specific to most generic.
# The parser takes the *right-most* match so "at least 5" wins over a bare "is".
CMPS = [
    (r"(-?\d+)\s+or\s+more", "gte"), (r"at\s+least\s+(-?\d+)", "gte"),
    (r"(-?\d+)\s+or\s+less", "lte"), (r"no\s+more\s+than\s+(-?\d+)", "lte"), (r"at\s+most\s+(-?\d+)", "lte"),
    (r"more\s+than\s+(-?\d+)", "gt"), (r"less\s+than\s+(-?\d+)", "lt"),
    # Outside the desk's published wording, but unambiguous: accept rather than fail.
    (r"(?:over|above|exceeds?|greater\s+than)\s+(-?\d+)", "gt"), (r"(?:under|below)\s+(-?\d+)", "lt"),
    (r"up\s+to\s+(-?\d+)", "lte"),
    # Negated comparators (the whole phrase wins over the comparator nested inside it).
    (r"(?:no|not)\s+less\s+than\s+(-?\d+)", "gte"), (r"not\s+(?:more\s+than|over|above|exceed(?:ing)?)\s+(-?\d+)", "lte"),
    (r"not\s+(?:below|under)\s+(-?\d+)", "gte"),
    (r"not\s+at\s+least\s+(-?\d+)", "lt"), (r"not\s+at\s+most\s+(-?\d+)", "gt"),
    (r"not\s+(-?\d+)\s+or\s+more", "lt"), (r"not\s+(-?\d+)\s+or\s+less", "gt"),
    (r"(?:is\s+not\s+equal\s+to|is\s+something\s+other\s+than|does\s+not\s+equal)\s+(?:the\s+number\s+)?(-?\d+)", "neq"),
    (r"(?:equals|equal\s+to|is\s+exactly|is|was|=)\s+(?:the\s+number\s+)?(-?\d+)\b", "eq"),
]


def num_cmp(a):
    """Extract (operator, integer) from a numeric phrase, or None.

    Handles explicit comparators plus zero-phrasings such as "no cash-outs"
    (which mean == 0, not "missing").
    """
    found = []
    for pat, op in CMPS:
        for m in re.finditer(pat, a):
            found.append((m.start(), m.end(), op, int(m.group(1))))
    # A match nested inside a longer one is only a piece of it ("more than" inside "not more than").
    found = [f for f in found if not any(g is not f and g[0] <= f[0] and g[1] >= f[1] and (g[1] - g[0]) > (f[1] - f[0]) for g in found)]
    best = None
    for st, _e, op, v in found:
        # Right-most match wins: the comparator nearest the number.
        if best is None or st > best[0]:
            best = (st, op, v)
    if not best:
        # Natural-language zero: "no X", "hasn't made any", "zero" ...
        if re.search(r"\bno\s+outpay|\bnot\s+(?:made|sent)\s+any|\bnone\b|\bhasn't\s+(?:made|sent)|\bzero\b|\bno\s+(?:card|failed|bill|mfs|cash)", a):
            return "eq", 0
        return None
    return best[1], best[2]


def leaf(f, op, v=None):
    """Construct one condition-tree leaf."""
    return {"fact": f, "op": op, "value": v}


def quoted(a, ctx):
    """Return the quoted string referenced by a qN placeholder, or None."""
    m = re.search(r"\bq(\d+)\b", a)
    if not m:
        return None
    return ctx["quotes"][int(m.group(1))]


def list_cmp(a, ctx):
    """Resolve in/not_in/contains_any list tokens to (op, list-of-strings)."""
    m = re.search(r"\b(containsany|notin|in)_l(\d+)\b", a)
    if m:
        op = {"containsany": "contains_any", "notin": "not_in", "in": "in"}[m.group(1)]
        return op, [ctx["quotes"][i] for i in ctx["lists"][int(m.group(2))]]
    # The "empty list" phrasings become the empty list value (often false).
    m = re.search(r"\b(containsany|notin|in)_empty\b", a)
    if m:
        op = {"containsany": "contains_any", "notin": "not_in", "in": "in"}[m.group(1)]
        return op, []
    return None


def str_cmp(a, ctx):
    """eq/neq with a quoted string -> (op, str)"""
    s = quoted(a, ctx)
    if s is None:
        return None
    # Negation may be phrased in several ways around the quoted value.
    if has(a, r"is\s+not\s+equal\s+to", r"something\s+other\s+than", r"\bis\s+not\b", r"\bnot\s+equal"):
        return "neq", s
    return "eq", s


def numeric_leaf(fact, a, require=True):
    """Build a numeric comparison leaf; tolerates 'missing' and optional comparators."""
    c = num_cmp(a)
    if not c:
        if has(a, r"missing"):
            return leaf(fact, "is_missing")
        if require:
            raise Fail("no numeric comparator: " + a)
        return None
    return leaf(fact, c[0], c[1])


def _resolve_core(a, ctx):
    """Map one lowercased atom phrase onto a fact/op/value leaf.

    This is a long, ordered cascade of keyword rules. Order matters: specific
    constructions (lists, memos, "never paid this payee", ...) are tested
    before generic ones (amounts, event type), and unrecognised text raises
    Fail so the compiler can try the LLM / salvage path instead.
    """
    # Collapse whitespace and turn percent wording into the pct marker.
    a = re.sub(r"\s+", " ", a.strip())
    a = re.sub(r"\bpercent(?:age)?\b|%", " pct ", a)
    # --- missing
    if has(a, r"\bismissing\b|\bis missing\b|\bis null\b"):
        miss = True
    else:
        miss = False
    # --- window / unit extraction
    # W is the window size in minutes when the phrase describes a count/sum
    # over the last N minutes. Several phrasings are supported; the matched
    # window text is removed from the atom so it cannot confuse value parsing.
    W = None
    mw = re.search(r"(?:in|over|within|during|across)?\s*the\s+(?:last\s+|past\s+|previous\s+|preceding\s+)?(\d+)\s+minutes?(?:\s+(?:before|prior\s+to|leading\s+up\s+to)\s+(?:this|the\s+current|it)(?:\s+\w+)?)?", a)
    if not mw:
        mw = re.search(r"(?:in|over)\s+(?:the\s+)?(?:last|past|previous)\s+(\d+)\s+minutes?", a)
    if not mw:
        mw = re.search(r"(\d+)\s+minutes?\s+(?:before|prior\s+to)\s+(?:this|the\s+current)(?:\s+\w+)?", a)
    # "N minutes ago" is a recency value, not a window: leave it in place.
    if mw and not re.search(r"minutes?\s+ago", mw.group(0)):
        W = int(mw.group(1))
        a = a[:mw.start()] + " " + a[mw.end():]
    # Normalize remaining "<N> units" phrases to the bare number ("30 days
    # ago or more" -> "30 or more") so the comparator regexes can read them.
    a = re.sub(r"(\d+)\s+(?:minutes?|days?)\s+ago", r"\1", a)
    a = re.sub(r"(\d+)\s+days?\s+old", r"\1", a)
    a = re.sub(r"(\d+)\s+days?\b", r"\1", a)
    a = re.sub(r"(\d+)\s+times?\b", r"\1", a)
    a = re.sub(r"\s+", " ", a).strip()
    # Inclusion markers: "counting this one" changes which event set is summed.
    inc = has(a, r"\bincthis\b", r"including\s+(?:this|the\s+current)", r"counting\s+(?:this|the\s+current)", r"this\s+one\s+included", r"this\s+(?:one\s+)?also\s+counts", r"\binclusive\b")
    exc = has(a, r"\bexcthis\b")
    # Remembered for the post-check in resolve_atom (window + inclusion must match the keyword exactly).
    ctx["_win"] = (W, inc and not exc, exc)
    # Device-scoped phrasing ("from the same device").
    same_dev = has(a, r"same\s+device|this\s+device|that\s+device|the\s+device|from\s+a\s+device|one\s+device")
    cnt_word = has(a, r"\bnumber\s+of\b", r"\bcount\b", r"\bhow\s+many\b", r"or\s+more\b", r"at\s+least", r"more\s+than", r"less\s+than", r"or\s+less", r"no\s+more\s+than")

    # ---------------- list / string ops first for free-text fields
    # Resolve "in/not_in/contains_any" token early; several field branches use it.
    lc = list_cmp(a, ctx)

    # --- memo
    if has(a, r"\bmemo\b"):
        if has(a, r"transfers_cashouts"):
            f = "f.last_out_memo"
        elif has(a, r"(?:previous|last|earlier|latest)\s+transfer", r"transfer\s+before"):
            f = "f.last_memo"
        else:
            f = "event.memo"
        if miss:
            return leaf(f, "is_missing")
        if lc:
            return leaf(f, lc[0], lc[1])
        sc = str_cmp(a, ctx)
        if sc:
            return leaf(f, sc[0], sc[1])
        raise Fail("memo atom")

    # --- booleans about the payee
    if has(a, r"never\s+(?:been\s+)?paid", r"not\s+(?:been\s+)?paid\s+(?:this\s+payee\s+)?before", r"first[- ]time\s+payee", r"\bnew\s+payee", r"payee\s+is\s+new", r"has\s+never\s+paid", r"never\s+paid\s+before"):
        if has(a, r"\bnot\s+a\s+new\s+payee", r"is\s+not\s+new", r"not\s+a\s+first"):
            return leaf("counterparty.is_new", "eq", False)
        if has(a, r"number\s+of|sum\s+of|total|largest"):
            pass
        else:
            if has(a, r"\bpayee\b|\bpaid\b"):
                return leaf("counterparty.is_new", "eq", True)
    if has(a, r"(?:has|have)\s+(?:already\s+)?(?:been\s+)?paid\s+(?:this\s+payee\s+)?before", r"previously\s+paid", r"already\s+paid\s+before", r"known\s+payee", r"not\s+(?:a\s+)?first-time", r"paid\s+before") and not has(a, r"never"):
        return leaf("counterparty.is_new", "eq", False)
    if has(a, r"confirmed\s+(?:as\s+)?(?:a\s+)?fraud"):
        return leaf("counterparty.confirmed_fraud", "eq", not has(a, r"\bnot\s+(?:been\s+)?confirmed", r"is\s+not\s+a\s+confirmed", r"hasn't\s+been\s+confirmed"))
    if has(a, r"home\s+city", r"usual\s+city", r"home\s+geo", r"customer's\s+home", r"home\s+town", r"usual\s+(?:place|location)") and quoted(a, ctx) is None and lc is None:
        neg = has(a, r"\bnot\b", r"away\s+from", r"outside", r"other\s+than", r"different\s+from", r"differs")
        return leaf("txn.geo_is_home", "eq", not neg)

    # --- beneficiary / payee days
    if has(a, r"beneficiary") and has(a, r"added|saved|since"):
        return numeric_leaf("counterparty.mins_since_beneficiary_add", a)
    if has(a, r"first\s+paid") and has(a, r"\d"):
        return numeric_leaf("counterparty.first_seen_days", a)

    # --- device / sim / reset / login recency
    if has(a, r"\bsim\b"):
        return numeric_leaf("f.mins_since_sim_swap", a)
    if has(a, r"password\s+reset|reset\s+(?:was|used)|\breset\b"):
        if has(a, r"method") and not has(a, r"minutes?\s+since") and quoted(a, ctx) is not None:
            sc = str_cmp(a, ctx)
            return leaf("f.last_reset_method", sc[0], sc[1])
        if miss:
            return leaf("f.mins_since_reset", "is_missing")
        return numeric_leaf("f.mins_since_reset", a)
    if has(a, r"device\s+change|changed\s+(?:the\s+)?device|moved\s+the\s+account") and not has(a, r"\bnew\s+device\s+(?:id\s+)?is\s+q"):
        if has(a, r"new\s+device") and quoted(a, ctx) is not None:
            sc = str_cmp(a, ctx)
            return leaf("f.new_device", sc[0], sc[1])
        if miss:
            return leaf("f.mins_since_device_change", "is_missing")
        return numeric_leaf("f.mins_since_device_change", a)
    if has(a, r"new\s+device") and quoted(a, ctx) is not None:
        sc = str_cmp(a, ctx)
        return leaf("f.new_device", sc[0], sc[1])

    # --- failed logins
    if has(a, r"fail(?:ed)?\s+(?:to\s+)?log\s*in", r"failed\s+log\s*ins?", r"failed\s+login", r"unsuccessful\s+log"):
        if has(a, r"minutes?\s+since", r"last\s+failed", r"latest\s+failed", r"most\s+recent\s+failed", r"previous\s+failed") and W is None:
            if miss:
                return leaf("f.mins_since_fail", "is_missing")
            return numeric_leaf("f.mins_since_fail", a)
        if same_dev or has(a, r"\bdevice\b"):
            return numeric_leaf("f.dev_fail_30m", a)
        if W == 25:
            return numeric_leaf("f.failed_25m", a)
        if W in (20, 30, 45, 60):
            return numeric_leaf(f"f.failed_logins_{W}m", a)
        return numeric_leaf("x.undefined", a)
    if has(a, r"successful\s+log\s*in", r"last\s+login", r"last\s+log\s+in", r"logged\s+in\s+successfully"):
        if miss:
            return leaf("f.mins_since_login", "is_missing")
        return numeric_leaf("f.mins_since_login", a)
    if has(a, r"different\s+devices", r"distinct\s+devices", r"number\s+of\s+devices"):
        return numeric_leaf("f.devices_60m", a) if W == 60 else numeric_leaf("x.undefined", a)
    if has(a, r"different\s+(?:customers|people|users)", r"distinct\s+customers"):
        return numeric_leaf("f.dev_people_60m", a) if W == 60 else numeric_leaf("x.undefined", a)

    # --- different agents / payers
    if has(a, r"different\s+(?:mfs\s+)?agents", r"distinct\s+agents"):
        return numeric_leaf("f.agents_90m", a) if W == 90 else numeric_leaf("x.undefined", a)
    if has(a, r"different\s+(?:accounts|senders|customers)", r"distinct\s+(?:accounts|senders)", r"number\s+of\s+(?:accounts|senders)") and has(a, r"payee|same\s+account|beneficiary|sent\s+money|sending|received"):
        # Only inclusive keywords exist at 30 and 15 minutes (the post-check rejects an explicit "not counting");
        # at 60 minutes both variants exist, so the wording decides (unstated -> the exclusive one).
        if W == 30:
            return numeric_leaf("f.cp_senders_30m", a)
        if W == 15:
            return numeric_leaf("f.senders_15m", a)
        if W == 60 and inc:
            return numeric_leaf("f.senders_to_cp_60m", a)
        if W == 60:
            return numeric_leaf("f.payers_60m", a)
        return numeric_leaf("x.undefined", a)

    # --- card
    if has(a, r"\bcard\b") and not has(a, r"card\s+is\s+q", r"card\s+id") and has(a, r"payments?|txn|transactions?|charges?"):
        if has(a, r"largest|biggest|highest|maximum|max\b"):
            if W == 30 and not inc:
                return numeric_leaf("f.card_max_30m", a)
            if W == 120:
                return numeric_leaf("f.card_max_120m", a)
            return numeric_leaf("x.undefined", a)
        if has(a, r"\b100\b") or has(a, r"small"):
            b = re.sub(r"(?:of\s+)?100\s+(?:or\s+less)", " ", a)
            return numeric_leaf("f.small_card_10m", b) if W == 10 else numeric_leaf("x.undefined", b)
        names = {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"}
        if W in names:
            return numeric_leaf(names[W], a)
        if W is not None:
            return numeric_leaf("x.undefined", a)

    # --- bills / cash-outs / transfers by window
    if has(a, r"bill\s+payments?") and not has(a, r"outpay") and W is not None:
        return numeric_leaf("f.bills_20m", a) if W == 20 else numeric_leaf("x.undefined", a)
    if has(a, r"cash-outs?") and W is not None and not has(a, r"outpay"):
        if has(a, r"largest|biggest|highest|maximum"):
            return numeric_leaf("f.cash_max_45m", a) if W == 45 else numeric_leaf("x.undefined", a)
        if has(a, r"same\s+customer|customer\b") and not has(a, r"same\s+account"):
            return numeric_leaf("f.cash_count_60m", a) if W == 60 else numeric_leaf("x.undefined", a)
        return numeric_leaf("f.cashouts_10m", a) if W == 10 else numeric_leaf("x.undefined", a)
    if has(a, r"largest|biggest|highest|maximum") and has(a, r"transfer"):
        return numeric_leaf("f.tr_max_60m", a) if W == 60 else numeric_leaf("x.undefined", a)
    if has(a, r"\b(?:sum|total)\b") and has(a, r"transfers?") and has(a, r"never\s+paid", r"first-time", r"new\s+payees?") and not has(a, r"outpay"):
        return numeric_leaf("f.out_new_sum_90m", a) if W == 90 else numeric_leaf("x.undefined", a)
    if has(a, r"\b10000\b") and W is not None and has(a, r"device"):
        b = re.sub(r"(?:of\s+)?10000\s+or\s+more", " ", a)
        return numeric_leaf("f.dev_big_60m", b) if W == 60 else numeric_leaf("x.undefined", b)
    if has(a, r"\b(?:sum|total)\b") and has(a, r"transfers_logins") and not has(a, r"outpay") and W is not None:
        return numeric_leaf("f.cust_amt_60m", a) if W == 60 else numeric_leaf("x.undefined", a)

    # --- outgoing payments
    # These all key on the "outpay" token produced by prep(). Only the exact
    # windows offered by the keyword table are valid; anything else becomes
    # x.undefined (a deliberately never-true fact), never a near substitute.
    if has(a, r"outpay"):
        if has(a, r"minutes?\s+since", r"since\s+the\s+(?:last|previous|latest)", r"(?:last|previous|latest)\s+outpay") and W is None:
            if miss:
                return leaf("f.mins_since_out", "is_missing")
            return numeric_leaf("f.mins_since_out", a)
        if has(a, r"\bsum\b", r"\btotal\b", r"amount\s+of", r"worth"):
            if has(a, r"first[- ]time|never\s+paid|new\s+payee") and W == 90:
                return numeric_leaf("f.out_new_sum_90m", a)
            if inc and W == 30:
                return numeric_leaf("f.out_sum_30m_inc", a)
            if W in (15, 30, 60, 90):
                return numeric_leaf(f"f.out_sum_{W}m", a)
            return numeric_leaf("x.undefined", a)
        if W in (10, 15, 20, 25, 30):
            return numeric_leaf(f"f.out_count_{W}m", a)
        if W == 60:
            return numeric_leaf("f.out_cnt_60m", a)
        return numeric_leaf("x.undefined", a)

    # --- built-ins
    # Session/event facts that are not window features: average amount,
    # available balance, hour of day.
    if has(a, r"\bpct\b") and has(a, r"average|monthly|avg"):
        return numeric_leaf("txn.amount_pct_of_monthly_avg", a)
    if has(a, r"\bbalance\b|could\s+still\s+spend|available\s+funds"):
        return numeric_leaf("account.balance", a)
    if has(a, r"\bhour\b|o'clock"):
        return numeric_leaf("txn.hour", a)

    # --- customer profile
    if has(a, r"age\s+band", r"\baged\b", r"\bage\b") and not has(a, r"account\s+age", r"account\s+(?:is|was)"):
        m = re.search(r"(?:aged|age\s+band(?:\s+is)?|age\s+is|age\s+of)\s+(\d+)\s*(?:-|to)\s*(\d+)", a)
        if m:
            return leaf("event.customer.age_band", "eq", f"{m.group(1)}-{m.group(2)}")
        if has(a, r"\b60\s+or\s+more", r"60\+", r"\b60\s+or\s+over", r"\b60\s+and\s+(?:above|over)"):
            return leaf("event.customer.age_band", "eq", "60+")
        sc = str_cmp(a, ctx)
        if sc:
            return leaf("event.customer.age_band", sc[0], sc[1])
        raise Fail("age band")
    if has(a, r"account\s+(?:is|was|has\s+been)?\s*(?:opened|open)", r"account\s+age", r"opened\s+\d+", r"account\s+(?:is|was)\s+\d+", r"account\s+is\s+(?:newer|older)"):
        return numeric_leaf("event.customer.account_age_days", a)
    if has(a, r"last\s+active", r"inactive", r"was\s+last\s+active", r"\bactive\b", r"dormant\s+for", r"no\s+activity"):
        return numeric_leaf("event.customer.last_active_days", a)
    if has(a, r"average\s+monthly"):
        return numeric_leaf("event.customer.avg_monthly_out", a)
    seg = None
    for w, v in SEGMENTS:
        if re.search(r"\b" + w, a):
            seg = v
            break
    if seg and (has(a, r"segment", r"customers?\b", r"\bis\s+" + seg.lower().split("_")[0])):
        if lc:
            return leaf("event.customer.segment", lc[0], lc[1])
        neg = has(a, r"\bnot\b", r"something\s+other\s+than")
        return leaf("event.customer.segment", "neq" if neg else "eq", seg)
    if has(a, r"segment"):
        if lc:
            return leaf("event.customer.segment", lc[0], lc[1])
        sc = str_cmp(a, ctx)
        if sc:
            return leaf("event.customer.segment", sc[0], sc[1])
    if has(a, r"home\s+(?:city|geo|district)", r"usual\s+(?:city|district|place|location)", r"customer's\s+home"):
        sc = str_cmp(a, ctx)
        if lc:
            return leaf("event.customer.home_geo", lc[0], lc[1])
        if sc:
            return leaf("event.customer.home_geo", sc[0], sc[1])

    # --- payment attributes
    rails = [v for k, v in ENUM_RAILS.items() if re.search(r"\b" + k + r"\b", a)]
    if rails and has(a, r"rail", r"sent\s+(?:by|over|through|via|on)", r"via\b", r"transfer"):
        neg = has(a, r"\bnot\b", r"something\s+other\s+than", r"other\s+than")
        return leaf("event.rail", "neq" if neg else "eq", rails[0])
    if has(a, r"\brail\b"):
        if lc:
            return leaf("event.rail", lc[0], lc[1])
        sc = str_cmp(a, ctx)
        if sc:
            return leaf("event.rail", sc[0], sc[1])
    if has(a, r"entry\s+mode", r"used\s+online", r"made\s+online", r"online\s+card", r"point\s+of\s+sale", r"\bpos\b", r"card\s+was\s+used\s+online", r"\bonline\b"):
        pos = has(a, r"point\s+of\s+sale", r"\bpos\b", r"in\s+person", r"in-store")
        sc = str_cmp(a, ctx) if has(a, r"entry\s+mode") else None
        if sc:
            return leaf("event.entry_mode", sc[0], sc[1])
        neg = has(a, r"\bnot\b")
        return leaf("event.entry_mode", "neq" if neg else "eq", "POS" if pos else "ONLINE")
    for kw, f in (("merchant\\W+s?\\s*(?:country)", "event.merchant.country"), ("merchant\\W+s?\\s*categor", "event.merchant.category"),
                  ("merchant\\W+s?\\s*id", "event.merchant.id")):
        pass
    if has(a, r"merchant") or has(a, r"\bcategory\b", r"\bcountry\b"):
        if has(a, r"countr"):
            f = "event.source_country" if has(a, r"remittance|source\s+country|sent\s+from") else "event.merchant.country"
        elif has(a, r"categor"):
            f = "event.biller_category" if has(a, r"bill") else "event.merchant.category"
        else:
            f = "event.merchant.id"
        if lc:
            return leaf(f, lc[0], lc[1])
        sc = str_cmp(a, ctx)
        if sc:
            return leaf(f, sc[0], sc[1])
        raise Fail("merchant atom")
    if has(a, r"biller\s+categor", r"\bbill\b.*\bq\d"):
        f = "event.biller_category"
        if lc:
            return leaf(f, lc[0], lc[1])
        sc = str_cmp(a, ctx)
        if sc:
            return leaf(f, sc[0], sc[1])
    if has(a, r"source\s+country", r"remittance.*from", r"sent\s+from\s+(?:the\s+)?country"):
        f = "event.source_country"
        if lc:
            return leaf(f, lc[0], lc[1])
        sc = str_cmp(a, ctx)
        if sc:
            return leaf(f, sc[0], sc[1])
    if has(a, r"\bsalary\b.*\bsource|\bsource\b|paid\s+by"):
        f = "event.source"
        if lc:
            return leaf(f, lc[0], lc[1])
        sc = str_cmp(a, ctx)
        if sc:
            return leaf(f, sc[0], sc[1])
    if has(a, r"customer(?:'s)?\s+(?:id|identifier)", r"customer\s+is\s+q\d"):
        f = "event.customer.id"
        if lc:
            return leaf(f, lc[0], lc[1])
        sc = str_cmp(a, ctx)
        if sc:
            return leaf(f, sc[0], sc[1])
    if has(a, r"account\s+id", r"\baccount\s+is\s+q\d", r"debited\s+account"):
        f = "event.account_id"
        if lc:
            return leaf(f, lc[0], lc[1])
        sc = str_cmp(a, ctx)
        if sc:
            return leaf(f, sc[0], sc[1])
    if has(a, r"\bagent\b"):
        f = "event.agent_id"
        if lc:
            return leaf(f, lc[0], lc[1])
        sc = str_cmp(a, ctx)
        if sc:
            return leaf(f, sc[0], sc[1])
    if has(a, r"payee'?s?\s+bank", r"counterparty\s+bank", r"bank\s+is\s+q"):
        f = "event.counterparty.bank"
        if lc:
            return leaf(f, lc[0], lc[1])
        sc = str_cmp(a, ctx)
        if sc:
            return leaf(f, sc[0], sc[1])
    if has(a, r"payee'?s?\s+name", r"payee\s+is\s+named"):
        f = "event.counterparty.name"
        if lc:
            return leaf(f, lc[0], lc[1])
        sc = str_cmp(a, ctx)
        if sc:
            return leaf(f, sc[0], sc[1])
    if has(a, r"payee'?s?\s+account", r"payee\s+account", r"recipient\s+account", r"sent\s+to\s+(?:the\s+)?account"):
        f = "event.counterparty.account_id"
        if lc:
            return leaf(f, lc[0], lc[1])
        sc = str_cmp(a, ctx)
        if sc:
            return leaf(f, sc[0], sc[1])
    if has(a, r"\bdevice\b"):
        f = "event.device_id"
        if lc:
            return leaf(f, lc[0], lc[1])
        sc = str_cmp(a, ctx)
        if sc:
            return leaf(f, sc[0], sc[1])
    if has(a, r"\bcard\s+(?:id\s+)?is\s+q", r"card\s+id"):
        f = "event.card_id"
        sc = str_cmp(a, ctx)
        if lc:
            return leaf(f, lc[0], lc[1])
        if sc:
            return leaf(f, sc[0], sc[1])
    if has(a, r"\bgeo\b", r"\bcity\b", r"\blocation\b", r"made\s+from\s+q", r"made\s+in\s+q"):
        f = "event.geo"
        if lc:
            return leaf(f, lc[0], lc[1])
        sc = str_cmp(a, ctx)
        if sc:
            return leaf(f, sc[0], sc[1])
    if has(a, r"\bamount\b", r"\bworth\b", r"is\s+for\s+\d", r"payment\s+is\s+(?:for\s+)?\d"):
        return numeric_leaf("event.amount", a)
    # --- event type
    for w, v in TYPES:
        if re.search(r"^(?:it(?:'s|\s+is)|this\s+is|the\s+event\s+is|the\s+payment\s+is)\s+(?:an?\s+)?" + re.escape(w) + r"s?$", a):
            return leaf("event.type", "eq", v)
        if re.search(r"^(?:it(?:'s|\s+is)|this\s+is|the\s+event\s+is)\s+not\s+(?:an?\s+)?" + re.escape(w) + r"s?$", a):
            return leaf("event.type", "neq", v)
    # --- unknown concepts: the desk may deliberately mention things the table lacks
    # (risk scores, unsupported windows, ...). These compile to x.undefined so
    # the rule stays syntactically valid but that clause never fires.
    if has(a, r"risk\s+score", r"\bscore\b", r"fraud\s+probability", r"\bvelocity\b", r"credit\s+(?:limit|score)"):
        c = num_cmp(a)
        if c:
            return leaf("x.undefined", c[0], c[1])
        if miss:
            return leaf("x.undefined", "is_missing")
    raise Fail("unrecognised atom: " + a)


def resolve_atom(a, ctx):
    """Resolve one atom, then verify the chosen window feature matches what the sentence asked for.

    A feature keyword is a fixed (family, key, window, current-event-inclusion) combination.  If the
    sentence states a different window, or explicitly includes/excludes the current event contrary to the
    keyword's definition, no keyword exists for what was asked: the atom becomes an undefined fact
    (reads as missing) instead of silently using a nearby feature.
    """
    ctx["_win"] = (None, False, False)
    lf = _resolve_atom_inner(a, ctx)
    W, inc, exc = ctx.get("_win", (None, False, False))
    spec = FEATS.get(lf.get("fact")) if isinstance(lf, dict) else None
    if spec and spec["w"] is not None:
        # grouping key: an explicit "the same card / account / customer / device / payee" must be the keyword's own key
        said = {KEYWORDS[x or y] for x, y in re.findall(r"\bsame\s+(card|account|customer|device|payee)\b|\bthis\s+(card|account|device)\b", a)}
        wrong_key = bool(said) and spec["key"] not in said
        if (W is not None and W != spec["w"]) or (inc and not spec["inc"]) or (exc and spec["inc"]) or wrong_key:
            lf = dict(lf, fact="x.undefined")
    return lf


# what each "same ..." noun means as a grouping key in the feature table (features.FEATS[...]["key"])
KEYWORDS = {"card": "card", "account": "acct", "customer": "cust", "device": "dev", "payee": "cp"}


def parse_condition(text, salvage=False, report=None):
    """Parse a full rule text into a condition tree.

    Args:
        text:    the desk's sentence (the action part is stripped by prep()).
        salvage: on unreadable clauses, keep placeholders instead of failing.
        report:  optional list filled with the unparsed clause texts.
    Raises Fail when the text is not fully understood and salvage is disabled.
    """
    # Rewrite/protect literals, then tokenize and parse structurally.
    t, quotes, lists = prep(text)
    toks = tokenize(t)
    ctx = {"quotes": quotes, "lists": lists, "salvage": salvage}
    p = P(toks, ctx)
    node = p.seq()
    # Leftover tokens mean the grammar did not consume the whole sentence.
    if p.i != len(toks):
        raise Fail("trailing tokens: " + " ".join(toks[p.i:]))
    if report is not None:
        report.extend(ctx.get("unparsed", []))
    return node


# "is (not) equal to the number N" / "the string \"...\"" constructions.
# Groups: (connective)(number|string)(qN placeholder | literal digits).
TYPED = re.compile(r"(is\s+not\s+equal\s+to|is\s+something\s+other\s+than|is\s+equal\s+to|equals|equal\s+to|is)\s+the\s+(number|string)\s+(?:q(\d+)|(-?\d+))")
# Same idea for bare true/false/null typed values.
TYPED_BOOL = re.compile(r"(is\s+not\s+equal\s+to|is\s+something\s+other\s+than|equals|is\s+equal\s+to)\s+(true|false|null)\b")


def _resolve_atom_inner(a, ctx):
    """Resolve a typed-literal atom, then fall back to the keyword cascade.

    The typed forms ("... equals the number 1", '... is the string "5000"')
    need the value's JSON type preserved, so they are handled before
    _resolve_core: the typed part is replaced with a harmless "is 0" so the
    field/keyword part can still be identified, then op/value are overwritten.
    """
    a = re.sub(r"\s+", " ", a.strip())
    m = TYPED.search(a)
    if m:
        # Negated connectives start with "is not"/"is something".
        neg = m.group(1).startswith(("is not", "is something"))
        if m.group(2) == "number":
            val = int(m.group(4) or 0) if m.group(4) is not None else None
            if val is None:
                raise Fail("typed number")
            repl = f" is {val} "
        else:
            if m.group(3) is None:
                raise Fail("typed string")
            val = ctx["quotes"][int(m.group(3))]
            repl = f" is q{m.group(3)} is 0 "
        # Resolve the surrounding field phrase with the typed part neutralized.
        lf = _resolve_core(a[:m.start()] + repl + a[m.end():], ctx)
        if "fact" not in lf:
            raise Fail("typed on group")
        # ... then impose the type-correct operator/value.
        lf["op"] = "neq" if neg else "eq"
        lf["value"] = val
        return lf
    m = TYPED_BOOL.search(a)
    if m:
        neg = m.group(1).startswith(("is not", "is something"))
        val = {"true": True, "false": False, "null": None}[m.group(2)]
        lf = _resolve_core(a[:m.start()] + " is 0 " + a[m.end():], ctx)
        lf["op"] = "neq" if neg else "eq"
        lf["value"] = val
        return lf
    return _resolve_core(a, ctx)
