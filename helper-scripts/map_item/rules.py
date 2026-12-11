"""
Registry of known Python → JavaScript translation pitfalls for the
Zeeschuimer auto-generator.

Each `TranslationError` record drives three things in
`map_item/converter.py`:

- The "things to get right" section of the LLM prompt.
- The "before submitting" verification checklist.
- The regex-based lint pass over LLM output.

Cross-repo workflow:

- `translation-errors.md` (in the Zeeschuimer repo) is the freeform
  observation log. Reviewers add entries there as new bugs surface.
- This file is the structured input for the prompt and linter. When an
  observation in the md is worth teaching the generator about, mirror it
  here using the same `id` as the md heading slug. Not every md entry
  needs a record — this is a curated subset.

Writing a record: say where the rule STOPS, and say it in the examples.
Every record here that has named a preferred operator has produced an
over-application in the next generated batch - `||` was over-applied to a
`dict.get` right after the record recommending it landed. The model follows
the `bad` and `good` lines more closely than the prose, so a boundary that
appears only in `prompt_rule` does not hold. Put the wrong-but-tempting form
in `bad` with a comment saying which rule it came from.

Three lint checks are too complex for a single regex and live as bespoke
code in `converter.lint_translation`:

- `class_needs_new` — variable-width lookbehind for `new `.
- `literal_newline_in_string` — JS string lexer.
- `regex_in_use` — heuristic regex-use detection.

Those records have `lint_pattern=None`; the bespoke check is the lint.

Some records have `lint_pattern=None` and no check behind them either, because
nothing here can catch them:

- `python_file_helpers` and `undefined_identifier` are about what the finished
  module ends up containing, not about the translation on its own. Each piece
  of a translation can be valid JavaScript while the module they are spliced
  into refers to something nobody defined. Comparing what the generated code
  uses against what it defines is a job for a JavaScript linter, and it is
  planned for Zeeschuimer, where the globals sit next to the file that
  declares them.
- A regex for `python-or-vs-js-falsy-vs-nullish` or for
  `-swallowing-a-deliberate-null` would have to flag `??`, which is also
  correct in `?? null`, `?? ''` and `?? new MissingMappedField(...)`, so it is
  everywhere in this output.

For those, the prompt and the checklist are the whole of it.
"""
import re
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class TranslationError:
    id: str
    prompt_rule: str
    bad: Optional[str] = None
    good: Optional[str] = None
    verify: Optional[str] = None
    lint_pattern: Optional[re.Pattern] = None
    # Message surfaced on the PR when `lint_pattern` matches. Defaults to
    # `prompt_rule`; set it separately when the regex is heuristic and can
    # false-positive, so the reviewer-facing warning can carry that caveat
    # without bloating the LLM prompt.
    lint_message: Optional[str] = None


RULES: list[TranslationError] = [

    # ---- Everything map_item uses has to exist ----

    TranslationError(
        id="python_file_helpers",
        prompt_rule=(
            "`map_item` is never the whole of what you have to translate. It leans on "
            "other things defined elsewhere in the same Python file, and every one of "
            "those it uses becomes an entry in `helpers_to_add`. There are three "
            "kinds, and all three have been dropped before: module-level functions "
            "written outside the class (douyin's `defined`, `stream_link`, "
            "`first_link`, `absolute_link`, `download_prevented`), `@staticmethod` "
            "helpers on the class (`get_chinese_number`, `get_centroid`, "
            "`_screen_name_from_media`, `extract_hashtags`), and class constants "
            "(`MEDIA_TYPE_PHOTO`, `HASHTAG_REGEX`). Read the whole file, not just "
            "`map_item`. Functions become `function`s and constants become `const`s, "
            "and the class prefix goes: Python `SearchDouyin.get_chinese_number(n)` "
            "becomes `getChineseNumber(n)`. Only ever write that call if you also "
            "emitted the function. Ignore the class's own settings — `type`, "
            "`category`, `title`, `description`, `extension`, `references` and the "
            "like are 4CAT bookkeeping and mean nothing in JavaScript."
        ),
        bad=(
            "map_item_function: `count: getChineseNumber(stats['user_count_str'])`\n"
            "helpers_to_add: []   // the function was never emitted"
        ),
        good=(
            "map_item_function: `count: getChineseNumber(stats['user_count_str'])`\n"
            "helpers_to_add: ['function getChineseNumber(num) { ... }']"
        ),
        verify=(
            "Every module-level function, `@staticmethod` and class constant that "
            "`map_item` uses has a matching entry in `helpers_to_add`."
        ),
        # Nothing here can catch this: it only shows up once the translation
        # has been spliced into the module. Prompt and checklist only.
        lint_pattern=None,
    ),
    TranslationError(
        id="undefined_identifier",
        prompt_rule=(
            "Every name `map_item_function` uses must exist somewhere: declared "
            "inside the function itself, emitted in `helpers_to_add`, on the "
            "Zeeschuimer globals list above, or provided by JavaScript itself. "
            "Nothing else is available. A name with nothing behind it is not a "
            "warning you can leave for the reviewer: the module throws on its "
            "first item and the whole datasource maps nothing."
        ),
        verify=(
            "Every name used in `map_item_function` is declared in it, listed in "
            "`helpers_to_add`, a Zeeschuimer global, or a JavaScript built-in."
        ),
        # Nothing here can catch this: it only shows up once the translation
        # has been spliced into the module. Prompt and checklist only.
        lint_pattern=None,
    ),

    # ---- Each Python function is its own translation ----

    TranslationError(
        id="sibling-parsers-deliberately-differ",
        prompt_rule=(
            "Where the Python holds several near-identical functions \u2014 Instagram's "
            "`parse_polaris_item`, `parse_graph_item` and `parse_itemlist_item`, X's "
            "`map_item_modern` and `map_item_legacy` \u2014 translate each one from its "
            "own body and leave the differences between them alone. They read "
            "different pages, which carry different data, so where they disagree "
            "they disagree on purpose. `parse_graph_item` writes "
            "`node['location'].get('name')` where `parse_itemlist_item` writes "
            "`node['location'].get('name') or ''`; carrying that `or ''` across "
            "turned a null into an empty string in the parser that wanted the null."
        ),
        bad="// the graph parser given `|| ''` because the itemlist parser beside it has one",
        good="// each parser keeps exactly the defaulting written in its own Python body",
        verify=(
            "Each Python function was translated from its own body; no default or "
            "guard was carried across from a similar function beside it."
        ),
        lint_pattern=None,
    ),

    # ---- Python syntax that does not exist in JavaScript ----

    TranslationError(
        id="python_keywords",
        prompt_rule=(
            "Python keywords don't exist in JavaScript: `None` → `null`, "
            "`True` / `False` → `true` / `false` (lowercase), `def name(...)` → `function name(...)`."
        ),
        bad="return None if not item.is_admin else True",
        good="return item.is_admin ? true : null",
        verify="No Python keywords (`None`, `True`, `False`, `def`) appear.",
        lint_pattern=re.compile(r"\b(?:None|True|False)\b|\bdef\s+\w+\s*\("),
    ),
    TranslationError(
        id="python_fstring",
        prompt_rule=(
            "Python f-strings (`f\"...\"` / `f'...'`) don't exist in JavaScript. Use "
            "template literals with backticks and `${...}` instead."
        ),
        bad='throw new Error(f"item {item.id} not found")',
        good="throw new Error(`item ${item.id} not found`)",
        lint_pattern=re.compile(r"\bf\"|\bf'"),
    ),
    TranslationError(
        id="unquoted_interpolation",
        prompt_rule=(
            "Even without an `f` prefix, `\"text {var}\"` / `'text {var}'` are literal "
            "text in JavaScript — no interpolation happens. Whenever the original Python "
            "used an f-string, the JS must use a template literal (backticks)."
        ),
        bad="throw new MapItemException('different user {user.id} and owner {owner.id}')",
        good="throw new MapItemException(`different user ${user.id} and owner ${owner.id}`)",
        verify="No `{var}` patterns remain inside single- or double-quoted strings.",
        lint_pattern=re.compile(r"""['"][^'"\n]*\{[a-zA-Z_$][\w$.]*\}[^'"\n]*['"]"""),
    ),
    TranslationError(
        id="python_from_import",
        prompt_rule=(
            "Python `from X import Y` doesn't exist in JavaScript. JavaScript uses "
            "`import { Y } from 'X'` — and only when really needed; Zeeschuimer helpers "
            "are globals, so `imports_to_add` is usually empty."
        ),
        bad="from common.lib.helpers import strip_tags",
        good="// (no import — strip_tags is a global from js/lib.js)",
        lint_pattern=re.compile(r"^\s*from\s+\S+\s+import\b", re.MULTILINE),
    ),

    # ---- dict.get is not a thing in JS ----

    TranslationError(
        id="dict_get",
        prompt_rule=(
            "Python `dict.get(k)` / `dict.get(k, default)` does not exist in "
            "JavaScript. Both forms become the global `py_get` listed above: "
            "`d.get(k)` is `py_get(d, k)` and `d.get(k, default)` is "
            "`py_get(d, k, default)`, which hands back the default only when the "
            "key is absent, exactly as Python does. Do NOT write `d[k] ?? default` "
            "for a `.get`: that also replaces a key the source did send as null, "
            "which Python keeps. Bare `d[k]` is fine where the value is only "
            "tested or passed straight on, but as a field of the mapped item it "
            "gives `undefined`, and the key then disappears from the output. "
            "Count the arguments before you write the call. A `.get(k)` with no "
            "default hands back `None` when the key is missing, which is `null`, so "
            "the whole translation is `py_get(d, k)` \u2014 two arguments. Supplying "
            "an empty string there is not a harmless tidy-up: it writes `''` into "
            "the dataset where 4CAT writes null, and it is the mistake these "
            "translations have repeated most often. Neither `??` NOR `||` belongs "
            "on a `.get`. The rule below asking you to prefer `||` over `??` is "
            "about translating Python's `or`; it stops at the edge of a `.get`, "
            "where the answer is `py_get` and no operator at all. `||` discards a "
            "stored `false` exactly as `??` discards a stored `null`."
        ),
        bad=(
            "user.get('name', 'anonymous')    // Python, not JavaScript\n"
            "user['name'] ?? 'anonymous'      // replaces a real null as well\n"
            "py_get(tweet, 'lang', '')        // Python was .get('lang'): no default to give\n"
            "userResult.is_blue_verified || ''  // Python was .get('is_blue_verified', ''):\n"
            "                                   // || also discards a stored false"
        ),
        good=(
            "py_get(user, 'name', 'anonymous')   // Python: user.get('name', 'anonymous')\n"
            "py_get(tweet, 'lang')               // Python: tweet.get('lang') -> null, not ''\n"
            "py_get(userResult, 'is_blue_verified', '')   // keeps a stored false"
        ),
        verify=(
            "The function contains zero `.get(` calls; every Python "
            "`.get(k, default)` became `py_get(d, k, default)`, and every bare "
            "`.get(k)` became `py_get(d, k)` with no second argument invented. No "
            "`.get` was translated with `||` or `??`."
        ),
        lint_pattern=re.compile(r"\.get\("),
        lint_message=(
            "`.get(` call found. Python `dict.get(k[, default])` does not exist "
            "in JavaScript — use the `py_get` global. NOTE: this check is a "
            "plain substring match, so it also flags legitimate JS `.get()` on "
            "`Map`, `URLSearchParams`, `Headers`, etc. — ignore the warning if "
            "the receiver is one of those."
        ),
    ),

    # ---- Falling back on a missing value: `||` and `??` are not the same ----

    TranslationError(
        id="python-or-vs-js-falsy-vs-nullish",
        prompt_rule=(
            "Python `a or b` falls back on ANY falsy left side: `None`, `''`, `0`, "
            "`False`, `[]`, `{}`. JavaScript `a ?? b` falls back ONLY on `null` and "
            "`undefined`, so an empty string or a zero on the left is kept and the "
            "fallback never runs. Translate Python `or` as JavaScript `||`, which "
            "falls back on the same values Python does. Save `??` for an explicit "
            "Python `is not None` test. Both examples below broke real output: X "
            "carries an empty string in its newer `core` / `avatar` / `banner` "
            "objects while the real value is still in `legacy`, so `??` blanked "
            "the author name, full name and avatar and left the post link pointing "
            "at `/i/web/status/<id>`; Instagram sends an empty-string author id, "
            "so `??` returns that instead of falling through to `pk`. Where the "
            "left side can be a dict or a list, `||` keeps an empty one that "
            "Python skips: write `py_truthy(a) ? a : b`. A "
            "`dict.get(k, default)` is not an `or` and takes neither operator "
            "— it is `py_get(d, k, default)`."
        ),
        bad=(
            "core['screen_name'] ?? legacy['screen_name'] ?? ''   // twitter map_user\n"
            "author['id'] ?? author['pk']                         // instagram get_author_id\n"
            "userResult.is_blue_verified || ''                    // NOT an `or`: the Python\n"
            "                                                     // is .get(k, '') -> py_get"
        ),
        good=(
            "core['screen_name'] || legacy['screen_name'] || ''\n"
            "author['id'] || author['pk']\n"
            "py_truthy(post['nativeCreator']) ? post['nativeCreator'] : post['native_creator']   // can be {}"
        ),
        verify=(
            "Every fallback that Python wrote with `or` uses `||`; `??` appears "
            "only where Python tested for null; and neither operator was put on "
            "a `.get`."
        ),
        # A regex flagging every `??` would bury the real cases: `?? null`,
        # `?? ''` and `?? new MissingMappedField(...)` are all correct and are
        # everywhere in this output. Prompt and checklist guidance only.
        lint_pattern=None,
    ),
    TranslationError(
        id="-swallowing-a-deliberate-null",
        prompt_rule=(
            "The mirror image of the rule above, and it bites even where the "
            "Python has no `or` in it at all. `??` is not a general-purpose "
            "fallback operator; it translates one specific Python idiom, an "
            "explicit test for null. Python's `dict.get(key, default)` hands back "
            "the default ONLY when the key is absent, so a key that is present and "
            "null gives null. `data?.[key] ?? default` collapses those two cases "
            "and turns a null the platform deliberately sent into the fallback. "
            "Use `py_get` for a `.get`, and reach for `??` only where the Python "
            "itself asked whether the value was null."
        ),
        bad=(
            "function defined(data, key, defaultValue = null) {\n"
            "    const value = data?.[key] ?? defaultValue;  // present null -> default\n"
            "    return value === '$undefined' ? defaultValue : value;\n"
            "}"
        ),
        good=(
            "function defined(data, key, defaultValue = null) {\n"
            "    const value = py_get(data, key, defaultValue);\n"
            "    return value === '$undefined' ? defaultValue : value;\n"
            "}"
        ),
        verify=(
            "No `??` stands in for a Python `dict.get(k, default)` — those are "
            "`py_get(d, k, default)`."
        ),
        # Linting this means linting `??`, which the record above already
        # explains is far too common in correct output to flag. The two records
        # are one misuse seen from either side, so they get the same treatment:
        # prompt and checklist guidance only.
        lint_pattern=None,
    ),
    TranslationError(
        id="-null-is-a-mistranslated-get",
        prompt_rule=(
            "Never write `|| null`. 4CAT's map_items do not use `or None`, so "
            "`|| null` in a translation is always a `.get(k)` that was given an "
            "operator, and it writes null where the platform sent an empty string, "
            "a zero or a false. A `.get(k)` is `py_get(d, k)`, with no operator at "
            "all. The rule stops at `null`: a Python `x or ''` is an `or`, and "
            "stays `x || ''`."
        ),
        bad=(
            "fields['mid'] || null          // weibo_comments; Python: fields.get('mid').\n"
            "                               // The `or` rule's `||`, put on a .get: an\n"
            "                               // empty mid became null instead of ''"
        ),
        good=(
            "py_get(fields, 'mid')          // Python: fields.get('mid')\n"
            "py_get(post, 'title') || ''    // Python: post.get('title') or '' - an `or`, so `||`"
        ),
        verify="The function contains no `|| null`.",
        # Unlike `??`, this can be linted: no 4CAT datasource writes `or None`,
        # so a match is the mistake in `bad` rather than a correct translation.
        lint_pattern=re.compile(r"\|\|\s*null\b"),
        lint_message=(
            "`|| null` found. No 4CAT map_item writes `or None`, so this is almost "
            "certainly a translated `.get(k)`, which is `py_get(d, k)`: `||` turns "
            "an empty string, a zero or a false that the platform sent into null. "
            "If the Python really does say `or None`, ignore this warning."
        ),
    ),

    TranslationError(
        id="translate-a-get-chain-link-by-link",
        prompt_rule=(
            "A chain of lookups is translated one link at a time, and each link "
            "keeps the form the Python gave THAT link. `obj['k']` stays `obj['k']` "
            "\u2014 the Python author chose to let it throw if the key is missing. "
            "`obj.get('k', d)` becomes `py_get(obj, 'k', d)`. Do not move the "
            "guarding to a different part of the chain, and do not drop the last "
            "links because the nesting is getting deep: that is where it went "
            "wrong. X's Python indexes four links and then guards the last two; "
            "the translation guarded the first four and then read `.legacy` and "
            "`.screen_name` straight off the result, which throws the moment a "
            "post has no `legacy`. When a chain runs past two or three links, put "
            "the intermediate results in local variables instead of nesting "
            "`py_get` inside itself \u2014 the nested form is where links get lost."
        ),
        bad=(
            "// Python: retweet['result']['core']['user_results']['result']\n"
            "//             .get('legacy', {}).get('screen_name', '')\n"
            "py_get(py_get(py_get(py_get(o, 'result', {}), 'core', {}), 'user_results', {}),\n"
            "       'result', {}).legacy.screen_name   // guards moved; throws on a missing legacy"
        ),
        good=(
            "const userResult = o['result']['core']['user_results']['result'];\n"
            "const legacy = py_get(userResult, 'legacy', {});\n"
            "const screenName = py_get(legacy, 'screen_name', '');"
        ),
        verify=(
            "Every lookup chain has the same guarded and unguarded links as its "
            "Python, in the same order, with nothing read straight off the end of "
            "a `py_get`."
        ),
        # Catching this means telling `py_get(...).x` (wrong) from
        # `py_get(...).map(...)` (fine) through nested brackets, which a regular
        # expression cannot balance. It is a value- and crash-level bug, so it
        # belongs to the comparator tier rather than to another pattern here.
        lint_pattern=None,
    ),

    # ---- `in` operator: substring check vs key existence ----

    TranslationError(
        id="in_operator_on_strings",
        prompt_rule=(
            "Python `'x' in some_string` is a substring check. JavaScript's `in` operator "
            "only works on objects (checking property names) — on a string it throws "
            "TypeError. Use `someString.includes('x')` instead."
        ),
        bad="if ('polaris' in item.__typename.toLowerCase()) { ... }",
        good="if (item.__typename.toLowerCase().includes('polaris')) { ... }",
        verify="No `'literal' in someStringExpression` — use `.includes(...)`.",
        # Conservative: only flag when the RHS ends in a known string method, since
        # `'key' in someObj` is legitimate JS for property checks.
        lint_pattern=re.compile(
            r"""['"][^'"]*['"]\s+in\s+[\w.\[\]]+\.(?:"""
            r"""toLowerCase|toUpperCase|toString|trim|trimStart|trimEnd|"""
            r"""slice|substring|substr|concat|charAt|normalize|repeat|"""
            r"""padStart|padEnd|replace|replaceAll)\s*\("""
        ),
    ),
    TranslationError(
        id="key_existence_vs_value_truthy",
        prompt_rule=(
            "Python `if node.get('X'):` is a *truthy check on the value* (false if the key "
            "is missing OR if the value is `None`/empty). The naive translation "
            "`if ('X' in node)` is a *key existence check* — true even when `node.X` is "
            "`null`. Subsequent property accesses then throw. Use `if (node.X)` or "
            "`if (node.X != null)`."
        ),
        bad="const usertags = 'usertags' in node ? node.usertags.in.map(...) : '';",
        good="const usertags = node.usertags ? node.usertags.in.map(...) : '';",
        lint_pattern=re.compile(r"'[^']+'\s+in\s+[a-zA-Z_$][\w$]*\s*\?"),
    ),

    # ---- Empty container is truthy in JS ----

    TranslationError(
        id="empty_container_truthy",
        prompt_rule=(
            "Empty `{}` and `[]` are TRUTHY in JavaScript but FALSY in Python. After "
            "`const user = node.user ?? {}`, `if (user)` is always true. Either guard on "
            "the original nullable BEFORE defaulting, or test it with `py_truthy(user)`."
        ),
        bad="const user = node.user ?? {};\nif (user) { /* always true */ }",
        good="const user = node.user;\nif (user) { /* meaningful */ }",
        verify="No `if (x)` guards where `x` was defaulted to `{}` or `[]` (always true in JS).",
    ),
    TranslationError(
        id="empty-collections-are-falsy-in-python-truthy-in-javascript",
        prompt_rule=(
            "The same difference bites without any default being added. Python "
            "counts `[]`, `{}`, `''` and `0` as false; JavaScript counts only `''` "
            "and `0`, so an empty array or object is TRUE there. `if some_list:` "
            "and `if (someList)` therefore take opposite branches on an empty "
            "list, and the JavaScript walks into the branch that reads "
            "`someList[0]` and throws. Write every Python truthy test on something "
            "that can be a list or an object as `py_truthy(x)`: in an `if`, in a "
            "conditional expression `a if x else b`, and in a yes/no flag. For a "
            "string, a number, a boolean or None it gives the same answer as a "
            "plain test, so it does no harm on a value that turns out not to be a "
            "collection. `if not some_list:` is the same bug mirrored: Python takes "
            "the 'nothing here' branch for `[]` and `if (!someList)` does not; "
            "write `!py_truthy(someList)`. This is about whether a collection holds "
            "anything at all. It is NOT the translation of `any(xs)`, which asks "
            "whether any element is itself truthy \u2014 see the next rule."
        ),
        bad=(
            "const videos_list = item['video']?.['bitRateList'];\n"
            "if (videos_list) {                     // [] is true in JavaScript\n"
            "    video_url = videos[0]['playApi'];  // TypeError on an empty list\n"
            "}\n"
            "is_image_post: py_get(item, 'imagePost') ? 'yes' : 'no'   // {} gives 'yes'"
        ),
        good=(
            "const videos_list = item['video']?.['bitRateList'];\n"
            "if (py_truthy(videos_list)) {\n"
            "    video_url = videos[0]['playApi'];\n"
            "}\n"
            "is_image_post: py_truthy(py_get(item, 'imagePost')) ? 'yes' : 'no'"
        ),
        verify=(
            "Every truthy test on something that can be a list or an object is "
            "`py_truthy(x)` rather than the value itself."
        ),
        # Goes by the shape of the guard, since nothing here can know the type:
        # a bare truthy test on something *named* like a collection. Over the
        # twelve generated blocks currently in Zeeschuimer it flags two lines,
        # both of them this bug. Names that read as booleans (`isX`, `hasX`) are
        # excluded, which is what the one false positive there looked like.
        lint_pattern=re.compile(
            r"if\s*\(\s*!?(?!(?:is|has)[A-Z])[a-zA-Z_$][A-Za-z0-9_$]*"
            r"(?:[Ll]ist|s)\s*\)"
        ),
        lint_message=(
            "Bare truthy check on a name that looks like a collection. An empty "
            "`[]` or `{}` is false in Python and true in JavaScript, so this takes "
            "the opposite branch on an empty list, and the code inside then "
            "indexes element `[0]` of it. Use `py_truthy(x)`. NOTE: the check "
            "goes by the name, so a "
            "plural holding a string or a boolean is a false positive — ignore "
            "the warning if the value is not a list or an object."
        ),
    ),

    TranslationError(
        id="translate-the-test-not-one-that-looks-like-it",
        prompt_rule=(
            "Write the test the Python wrote, not one that looks near enough. Three "
            "substitutions have gone wrong. First, Python `if x:` is a truthiness "
            "test, and for a plain value JavaScript's `if (x)` is the same test: "
            "`0`, `''`, `null` and `undefined` are false on both sides. "
            "`if (x != null)` is a DIFFERENT test \u2014 it keeps `0` and `''`, which "
            "Python drops. Instagram guards its coordinates with "
            "`if node['location'].get('lat')`, so a latitude of exactly 0 leaves "
            "`location_latlong` empty; written as `!= null` it produces `'0,4.9'`. "
            "Second, Python `any(xs)` asks whether any ELEMENT is truthy, which is "
            "`xs.some(Boolean)` \u2014 NOT `xs.length`. A list of empty strings has a "
            "length but nothing truthy in it, so `xs.length` joins them into `','` "
            "where Python returns `''`. Third, a truthiness test is not a type "
            "test. Weibo's `long_text.get('content')` came back as "
            "`typeof longText.content === 'string'`, which accepts an empty string "
            "where Python falls back to `text_raw`. A Python `isinstance(x, str)` "
            "is a type test, and stays `typeof x === 'string'`. For a truthy test "
            "on a list or object itself, the rule above applies instead."
        ),
        bad=(
            "node.location.lat != null ? `${lat},${lng}` : ''   // Python: if ....get('lat')\n"
            "coauthors.length ? coauthors.join(',') : ''        // Python: if any(coauthors)\n"
            "typeof longText.content === 'string'               // Python: and long_text.get('content')"
        ),
        good=(
            "node.location.lat ? `${lat},${lng}` : ''\n"
            "coauthors.some(Boolean) ? coauthors.join(',') : ''\n"
            "longText.content\n"
            "typeof raw === 'string'                            // Python: isinstance(raw, str), a type test"
        ),
        verify=(
            "Every Python truthiness test is a plain truthy test in JavaScript "
            "rather than a null check or a type check, and every `any(xs)` is "
            "`xs.some(Boolean)`."
        ),
        # Linting this means flagging `!= null` and `.length`, both of which are
        # right far more often than they are wrong here. Prompt and checklist only.
        lint_pattern=None,
    ),

    # ---- Object identity ----

    TranslationError(
        id="class_needs_new",
        prompt_rule=(
            "`MappedItem`, `MissingMappedField`, and `MapItemException` are CLASSES — "
            "always `new MappedItem({...})`, `new MissingMappedField(...)`, "
            "`throw new MapItemException(...)`. Calling them bare returns `undefined` "
            "and silently breaks downstream."
        ),
        bad="return MappedItem({author: 'foo'})",
        good="return new MappedItem({author: 'foo'})",
        verify="Every `MappedItem(`, `MissingMappedField(`, and `MapItemException(` is preceded by `new`.",
        # Bespoke check in `lint_translation` (variable-width lookbehind).
        lint_pattern=None,
    ),
    TranslationError(
        id="object_reference_equality",
        prompt_rule=(
            "`!==` / `===` on objects compares references, not values. "
            "`caption !== new MissingMappedField('')` is always true because `new` "
            "creates a fresh object each call. Use `instanceof MissingMappedField` for "
            "type checks, or truthy-check the value directly."
        ),
        bad="caption !== new MissingMappedField('') ? caption.match(...) : ''",
        good="caption instanceof MissingMappedField ? '' : caption.match(...)",
        lint_pattern=re.compile(r"(?:!==|===)\s+new\s+[A-Z]"),
    ),

    # ---- Method calls on possibly-null receivers ----

    TranslationError(
        id="method_chain_on_nullable",
        prompt_rule=(
            "Calling a method on `null` / `undefined` throws TypeError. In Python the "
            "equivalent AttributeError is sometimes caught by 4CAT — but the JS "
            "`map_item` doesn't catch. Use optional chaining (`?.`) whenever the "
            "receiver could be null/undefined."
        ),
        bad="caption.match(/#(\\w+)/g).join(',')",
        good="caption?.match(/#(\\w+)/g)?.join(',') ?? ''",
        # No reliable static check — leave to reviewer.
        lint_pattern=None,
    ),

    # ---- Datetime: use the global helper ----

    TranslationError(
        id="datetime_helper_preferred",
        prompt_rule=(
            "For Python `datetime.utcfromtimestamp(t).strftime('%Y-%m-%d %H:%M:%S')`, "
            "use the global `formatUtcTimestamp(t)` helper from `js/lib.js` — NOT "
            "`new Date(t * 1000).toISOString()`. `.toISOString()` produces "
            "`2026-05-13T21:27:31.000Z` (T separator, milliseconds, Z), which doesn't "
            "match the Python output `2026-05-13 21:27:31`."
        ),
        bad="collected_at: new Date(node.taken_at * 1000).toISOString()",
        good="collected_at: formatUtcTimestamp(node.taken_at)",
        lint_pattern=re.compile(r"new\s+Date\([^)]+\)\.toISOString\(\)"),
    ),

    TranslationError(
        id="str-round-is-not-tofixed",
        prompt_rule=(
            "Python `str(round(x, n))` and JavaScript `x.toFixed(n)` do not produce "
            "the same string. `toFixed` always writes n decimal places, padding with "
            "zeros, so `(4.85).toFixed(6)` is `'4.850000'`. Python prints only what "
            "it needs, so `str(round(4.85, 6))` is `'4.85'`. X's `get_centroid` "
            "builds its coordinates this way, and the padded form went into the "
            "dataset as `'4.850000,52.350000'`. Round first and then let the number "
            "print itself: `String(Number(x.toFixed(n)))`."
        ),
        bad="const lon = ((ring[0][0] + ring[1][0]) / 2).toFixed(6);   // '4.850000'",
        good="const lon = String(Number(((ring[0][0] + ring[1][0]) / 2).toFixed(6)));   // '4.85'",
        verify=(
            "No `.toFixed(...)` result is used as the string itself where the Python "
            "wrote `str(round(...))`."
        ),
        lint_pattern=re.compile(r"\.toFixed\("),
        lint_message=(
            "`.toFixed(` found. It pads with zeros where Python's "
            "`str(round(x, n))` does not, turning a coordinate like `4.85` into "
            "`4.850000`. NOTE: the corrected form `String(Number(x.toFixed(n)))` "
            "contains `.toFixed(` as well \u2014 ignore the warning where the result "
            "is already wrapped in `Number(`."
        ),
    ),
    TranslationError(
        id="len-of-a-string-counts-characters",
        prompt_rule=(
            "Python `len(s)` counts characters. JavaScript `s.length` counts UTF-16 "
            "units, and an emoji or another character outside the Basic "
            "Multilingual Plane is two of them, so the two lengths differ on any "
            "text with emoji in it. Where the Python compares or stores the length "
            "of a string, write `[...s].length`, which counts characters as Python "
            "does. X's `get_full_text` keeps whichever of two versions of a post is "
            "longer, and with `.length` it picked the other one for an emoji-heavy "
            "post. The length of a list is the same on both sides and stays "
            "`.length`."
        ),
        bad="return noteText.length > text.length ? noteText : text;",
        good="return [...noteText].length > [...text].length ? noteText : text;",
        verify=(
            "Every `len()` of a string in the Python is `[...s].length` in the "
            "JavaScript."
        ),
        # `.length` on lists is everywhere and correct; nothing here can tell a
        # string from a list. Prompt and checklist only.
        lint_pattern=None,
    ),

    # ---- Regex translation traps ----

    TranslationError(
        id="regex_findall_capture_groups",
        prompt_rule=(
            "Python `re.findall(r'#(\\w+)', s)` returns CAPTURE GROUP contents "
            "(`['lotr']`). JavaScript `s.match(/#(\\w+)/g)` returns FULL MATCHES "
            "(`['#lotr']`) — capture groups are ignored with `/g`. For capture-group "
            "behavior use `[...s.matchAll(/.../g)].map(m => m[1])`, or post-process the "
            "full matches to strip the literal prefix."
        ),
        bad="caption.match(/#(\\w+)/g)?.join(',')",
        good="[...caption.matchAll(/#(\\w+)/g)].map(m => m[1]).join(',')",
        lint_pattern=re.compile(r"\.match\(\s*/[^/]*\([^/]*\)[^/]*/g\s*\)"),
    ),
    TranslationError(
        id="regex_in_use",
        prompt_rule=(
            "Regex translation between Python and JavaScript is fragile: flag syntax "
            "differs (`re.IGNORECASE` → `/.../i`), Python `re.compile(p).search(s)` "
            "becomes JS `s.match(p)` or `new RegExp(p).exec(s)`, and regex literals "
            "cannot span lines — encode any literal newline as `\\n`. Translate "
            "carefully and verify behavior end-to-end."
        ),
        # Bespoke check in `lint_translation` flags any regex use for human review.
        lint_pattern=None,
    ),

    # ---- String/regex literal syntax ----

    TranslationError(
        id="literal_newline_in_string",
        prompt_rule=(
            "JavaScript single- or double-quoted strings cannot contain a literal "
            "newline — syntax error. Python `\"\\n\".join(xs)` becomes JS "
            "`xs.join(\"\\n\")` — keep `\\n` as an escape sequence; never put a real "
            "newline inside the quotes. Template literals (backticks) may span lines."
        ),
        bad='lines.join("\n")  // raw newline = syntax error',
        good='lines.join("\\n")',
        verify="No string or regex literal contains a raw newline character — use `\\n`.",
        # Bespoke check in `lint_translation` (JS string lexer).
        lint_pattern=None,
    ),

    # ---- Imports: don't, unless you really must ----

    TranslationError(
        id="lib_js_import",
        prompt_rule=(
            "`js/lib.js` is loaded as a plain `<script>`, NOT an ES module. Its "
            "declarations (`MappedItem`, `MissingMappedField`, `MapItemException`, "
            "`strip_tags`, `readable_url`, `formatUtcTimestamp`) are GLOBALS. "
            "Never write `import { ... } from '../js/lib.js'` — that import fails at "
            "runtime."
        ),
        bad="import { MappedItem } from '../js/lib.js';",
        good="// (no import — MappedItem is global)",
        verify="`imports_to_add` is empty unless you really need an ES-module import (NOT for `MappedItem` etc.).",
        lint_pattern=re.compile(
            r"""import\s*(?:\{[^}]*\}|\*\s+as\s+\w+|\w+)\s+from\s+['"]\.\.?/js/lib\.js['"]"""
        ),
    ),
    TranslationError(
        id="bare_relative_path_import",
        prompt_rule=(
            "Every entry in `imports_to_add` must be a complete `import { ... } from '...'` "
            "statement. Never emit a bare relative path (like `'../js/lib.js'`) as an "
            "entry — JavaScript parses that as `..` `.` `/js/lib.js` and rejects the file."
        ),
        bad="imports_to_add: ['../js/lib.js']",
        good="imports_to_add: []  // helpers are globals; no import needed",
        # Surfaces in `imports_to_add`, not in the function body — not lint-able by
        # the regex pass over `map_item_function`.
        lint_pattern=None,
    ),

    # ---- JSON serialization difference ----

    TranslationError(
        id="undefined_dropped_from_json",
        prompt_rule=(
            "`JSON.stringify` omits keys whose value is `undefined`. Python's "
            "`json.dumps` serializes `None` as `null`, keeping the key. When the Python "
            "`map_item` explicitly returns `None` (or `\"\"`) for a missing field, the "
            "JS must explicitly assign `null` (or `\"\"`) — typically with `value ?? null` "
            "or `value ?? \"\"`, matching whichever Python uses for that field."
        ),
        bad="location_city: node.location.city  // undefined → key disappears from output",
        good="location_city: node.location.city ?? null  // matches Python's `None`",
        # Hard to lint statically (depends on per-field Python behavior).
        lint_pattern=None,
    ),
]


def get_regex_lint_rules() -> list[tuple[re.Pattern, str]]:
    """
    Return all (pattern, message) pairs for the regex-based lint pass. The
    message is the rule's `lint_message` when set, else its `prompt_rule`.

    Bespoke lint checks (class instantiation, literal newlines, regex use)
    are NOT included here — they live in `converter.lint_translation`
    and are tied to records by `id` in comments.
    """
    return [
        (r.lint_pattern, r.lint_message or r.prompt_rule)
        for r in RULES
        if r.lint_pattern is not None
    ]
