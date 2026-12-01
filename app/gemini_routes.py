# app/gemini_routes.py

import json
import asyncio
import re
from http import HTTPStatus
import os
import random
from flask import Blueprint, jsonify, request, current_app
from google.genai import types
from google import genai
from speechsuper import run_speech_super_assessment
from azure_speech import run_azure_assessment
from auth_check import api_key_required
from utils import (
    load_json_file,
    calculate_overall_band,
    safe_parse_response,
    format_rubric_for_prompt,
    ielts_to_cefr,
)

from gemini_prompts import (
    PROMPT_FC,
    PROMPT_PN,
    PROMPT_TR_LO,
    PROMPT_LR,
    PROMPT_GRA,
    FEEDBACK_REWRITE_NOTE,
)
from schemas import GradingResult

gemini_bp = Blueprint("gemini_main", __name__)


@gemini_bp.route("/exercises", methods=["GET"])
def list_exercises():
    all_exercises = load_json_file("criteria.json") or []
    items = [
        {
            "exerciseID": ex.get("exerciseID"),
            "taskType": ex.get("taskType", ""),
        }
        for ex in all_exercises
        if ex.get("exerciseID")
    ]
    return jsonify(items)


# --- Feedback clean-up (runs AFTER scoring; never touches the score) ---------
# Gemini sometimes breaks feedback rules that prompt wording alone cannot fix
# without shifting scores, so the remaining cases are filtered in code.

_FILLERS = {"uh", "um", "er", "uhm", "mm", "erm", "ah"}

# Quoted student words inside a suggestion: "You said: 'X'" / "Instead of 'X'".
# The closing quote must be followed by a non-letter so "it's" stays intact.
_STUDENT_QUOTE_RE = re.compile(
    r"(?:you said[:,]?|instead of)\s*(?:just\s+)?['\"“‘](.+?)['\"”’](?=[^\w]|$)",
    re.IGNORECASE,
)

# One IPA sound: a single symbol, or a diphthong / affricate written as two.
_SINGLE_SOUNDS = {
    "aɪ", "aʊ", "ɔɪ", "eɪ", "oʊ", "əʊ", "ɪə", "eə", "ʊə", "tʃ", "dʒ", "ju",
}
_IPA_PAREN_RE = re.compile(r"\s*\(\s*/([^/()]+)/\s*\)")


def _norm_words(text):
    words = re.findall(r"[\w']+", text.lower().replace("’", "'"))
    return [w for w in words if w not in _FILLERS]


def _segments(quote):
    """Split a quote on '...' and '/' into word lists (empty parts dropped)."""
    parts = re.split(r"\.{2,}|…|/", quote)
    return [ws for ws in (_norm_words(p) for p in parts) if ws]


def _contains(haystack, needle):
    n = len(needle)
    return any(haystack[i : i + n] == needle for i in range(len(haystack) - n + 1))


def _said(spoken, quote, slack=5):
    """True if the quote's words occur in order in the transcript within a
    short span. Gemini often drops repeated words when quoting ("should done
    her, her or she work" -> "should done her work"), so gaps are allowed, and
    a quote of 3+ words may have one word wrong ("in an other words" for
    "into an other words")."""

    def in_order(words):
        for start in (i for i, w in enumerate(spoken) if w == words[0]):
            j, end = start, start + len(words) + slack
            for w in words[1:]:
                j = next((k for k in range(j + 1, min(end, len(spoken))) if spoken[k] == w), None)
                if j is None:
                    break
            else:
                return True
        return False

    if in_order(quote):
        return True
    return len(quote) >= 3 and any(
        in_order(quote[:i] + quote[i + 1 :]) for i in range(len(quote))
    )


def _overlaps(strength, error, n=4):
    """True if a strength quote and an error quote share n consecutive words,
    or a 3-word strength quote sits inside the error quote. Shorter strength
    quotes are too generic ("also can") to compare."""
    if len(strength) < 3:
        return False
    if len(strength) < n:
        return _contains(error, strength)
    grams = {tuple(error[i : i + n]) for i in range(len(error) - n + 1)}
    return any(tuple(strength[i : i + n]) in grams for i in range(len(strength) - n + 1))


# The suggested correction: "It should be 'X'" / "you could say 'X'" / "Say 'X'".
_CORRECTION_RE = re.compile(
    r"(?:should be|(?:could|can|should|to) (?:just )?say|^say|try saying)[:,]?\s*['\"“‘](.+?)['\"”’](?=[^\w]|$)",
    re.IGNORECASE | re.MULTILINE,
)


def _quotes(text, pattern=_STUDENT_QUOTE_RE):
    return [ws for q in pattern.findall(text) for ws in _segments(q)]


def _shares(a, b, n=3):
    """True if two error quotes share n consecutive words (a shorter quote of
    2+ words must sit inside the other)."""
    short, long_ = sorted((a, b), key=len)
    if len(short) < n:
        return len(short) >= 2 and _contains(long_, short)
    grams = {tuple(long_[i : i + n]) for i in range(len(long_) - n + 1)}
    return any(tuple(short[i : i + n]) in grams for i in range(len(short) - n + 1))


_SPOKEN_STARTERS = {"and", "but", "so"}

# "You start many sentences with 'And'" — normal in speech, not a grammar error.
_AND_START_RE = re.compile(
    r"\b(?:start|begin)\w*\s+(?:\w+\s+){0,4}sentences?\s+with\s+['\"“‘]?(?:and|but|so)\b"
    r"|['\"“‘](?:and|but|so)['\"”’]\s+to\s+(?:start|begin)\s+(?:\w+\s+){0,4}sentences?",
    re.IGNORECASE,
)


# Two words of the same kind side by side ("whether if", "the a", "in on") are
# a speaker changing their mind mid-sentence, not a grammar error.
_SWAP_GROUPS = [
    {"whether", "if"},
    {"a", "an", "the"},
    {"in", "on", "at", "to", "for", "of", "with", "about", "from", "by"},
    {"i", "you", "he", "she", "it", "we", "they"},
    {"me", "him", "her", "us", "them"},
    {"my", "your", "his", "her", "its", "our", "their"},
    {"is", "are", "was", "were", "am"},
    {"do", "does", "did"},
    {"have", "has", "had"},
    {"will", "would", "can", "could", "should", "may", "might", "must"},
]


def _change_of_mind(quote, fixes):
    """True if the quote has two same-kind words side by side and the fix just
    deletes one of them ("whether if you want" -> "if you want")."""
    for i in range(len(quote) - 1):
        a, b = quote[i], quote[i + 1]
        if a == b or not any(a in g and b in g for g in _SWAP_GROUPS):
            continue
        if len(quote) == 2:  # Instead of "whether if"
            return True
        for fix in fixes:
            for drop in (i, i + 1):
                rest = quote[:drop] + quote[drop + 1 :]
                if len(fix) >= 2 and _contains(rest, fix) and not _contains(quote, fix):
                    return True
    return False


def _no_real_fix(quote, fix, spoken):
    """True if the "correction" does not fix any grammar: it is the student's
    words again with only fillers or a starting 'And/But/So' removed, or it
    just finishes the student's unfinished last sentence."""
    strip = lambda ws: ws[1:] if ws and ws[0] in _SPOKEN_STARTERS else ws
    if strip(quote) == strip(fix):
        return True
    if spoken[-len(quote) :] != quote:
        return False
    # Finishing the last sentence: the fix is the end of the quote (or all of
    # it) plus at most two new words ("...as an unofficial" -> "as an
    # unofficial activity").
    head = fix[: max(len(fix) - 2, 1)]
    return any(
        fix[:k] == quote[-k:] and len(fix) - k <= 2 for k in range(len(head), len(fix) + 1)
    )


def _clean_gra_feedback(feedback, transcript, lr_feedback=None):
    """Clean GRA improvements, then drop strengths whose quote overlaps an
    improvement's quoted error.

    Improvements are dropped when the "correction" is the student's own words
    again (e.g. only an 'um' removed), when they quote words the student never
    said, or when they repeat an error LR already covers (wrong words in a
    phrase are vocabulary). The last two checks are fuzzy, so they never
    empty the list on their own."""
    spoken = _norm_words(transcript)
    lr_quotes = [
        ws
        for imp in (lr_feedback or {}).get("improvements", [])
        for ws in _quotes(imp.get("suggestion", ""))
    ]
    real, fuzzy_dropped = [], []
    for imp in feedback.get("improvements", []):
        text = imp.get("suggestion", "")
        quotes, fixes = _quotes(text), _quotes(text, _CORRECTION_RE)
        if any(_no_real_fix(q, f, spoken) for q in quotes for f in fixes):
            reason = "correction is the same as the original"
        elif any(_change_of_mind(q, fixes) for q in quotes):
            reason = "looks like a change of mind, not an error"
        elif _AND_START_RE.search(imp.get("point", "") + " " + text):
            reason = "starting a sentence with 'And' is normal in speech"
        elif any(not _said(spoken, ws) for ws in quotes):
            reason = "quote not in transcript"
        elif any(_shares(q, l) for q in quotes for l in lr_quotes):
            reason = "already covered by LR"
        else:
            real.append(imp)
            continue
        current_app.logger.info(
            f"Feedback clean-up: GRA improvement dropped ({reason}): {imp.get('point')}"
        )
        if reason in ("quote not in transcript", "already covered by LR"):
            fuzzy_dropped.append(imp)
    if not real and fuzzy_dropped:
        current_app.logger.info(
            "Feedback clean-up: no GRA improvement left; keeping the fuzzy-dropped ones"
        )
        real = fuzzy_dropped
    feedback["improvements"] = real
    error_quotes = [ws for imp in real for ws in _quotes(imp.get("suggestion", ""))]

    kept_strs = []
    for st in feedback.get("strengths", []):
        segs = _segments(st.get("quote", ""))
        if any(_overlaps(s, e) for s in segs for e in error_quotes):
            current_app.logger.info(
                f"Feedback clean-up: GRA strength dropped (quote is also an error): {st.get('quote')}"
            )
            continue
        kept_strs.append(st)
    feedback["strengths"] = kept_strs
    return feedback


# Used when GRA has no improvement left, so every answer gets one thing to
# work on. Kept general on purpose: a named structure won't suit every task.
_GRA_NEXT_STEP = {
    "point": "To reach a higher band, keep using a wide range of grammar.",
    "suggestion": "It's important to use a range of structures and complex sentences to show that you are confident with English grammar.",
}


def _add_gra_next_step(feedback):
    if not feedback.get("improvements"):
        current_app.logger.info("Feedback clean-up: no GRA improvement; added a next-step tip")
        feedback["improvements"] = [dict(_GRA_NEXT_STEP)]
    return feedback


# "Auxiliary" is the standard term students are taught; the prompt bans
# "modal verb", so Gemini falls back to the informal "helping verb".
_HELPING_VERB_RE = re.compile(r"\b(?:(a) )?(h)elping verb", re.IGNORECASE)


def _use_standard_terms(feedback):
    def repl(m):
        article, h = m.group(1), m.group(2)
        word = ("A" if h.isupper() else "a") + "uxiliary verb"
        return f"{article}n {word}" if article else word

    def fix(text):
        return _HELPING_VERB_RE.sub(repl, text)

    feedback["summary"] = fix(feedback.get("summary", ""))
    for item in feedback.get("strengths", []) + feedback.get("improvements", []):
        for key in ("point", "suggestion"):
            if key in item:
                item[key] = fix(item[key])
    return feedback


def _strip_word_ipa(text):
    """Remove bracketed IPA that spells a whole word, e.g. 'daughters'
    (/dɔːtərz/); keep a single sound such as 'the 'th' (/ð/)'."""

    def repl(m):
        sound = re.sub(r"[ˈˌː.]", "", m.group(1).strip())
        return m.group(0) if len(sound) == 1 or sound in _SINGLE_SOUNDS else ""

    return _IPA_PAREN_RE.sub(repl, text)


PN_MAX_IMPROVEMENTS = 3


def _clean_pn_feedback(feedback):
    feedback["improvements"] = feedback.get("improvements", [])[:PN_MAX_IMPROVEMENTS]
    feedback["summary"] = _strip_word_ipa(feedback.get("summary", ""))
    for item in feedback.get("strengths", []):
        item["point"] = _strip_word_ipa(item.get("point", ""))
    for item in feedback.get("improvements", []):
        item["point"] = _strip_word_ipa(item.get("point", ""))
        item["suggestion"] = _strip_word_ipa(item.get("suggestion", ""))
    return feedback


# PN feedback for a high final band (boss): no specific examples, which picked
# out sounds that were actually fine and made "excellent" read as "not
# excellent". One general strength and one general tip, worded a few ways.
PN_GENERAL_FROM_BAND = 7.5
_PN_GENERAL_STRENGTHS = (
    "You show a wide range of good features, with only occasional minor issues.",
    "Your pronunciation shows many good features, and small issues are rare.",
    "You use a wide range of pronunciation features well, with only a few small slips.",
)
_PN_GENERAL_TIPS = (
    "Keep listening to a range of authentic English and practising your speaking.",
    "Keep listening to different kinds of real English, such as podcasts, films "
    "and conversations, and keep practising your speaking.",
    "Continue to listen to a variety of authentic English and practise speaking "
    "as often as you can.",
)

# Audio note. SpeechSuper sets a warning for noisy / silent audio. Otherwise
# a very high share of "missing" sounds is the best sign the recording, not
# the speaker, is the problem (e.g. 2113508006: 53% missing; n.jepps, examiner
# PN 9: 36%). Normal recordings stay under ~27%.
PN_MISSING_RATE_NOTE = 30
PN_AUDIO_NOTE = (
    "Some sounds were hard to hear in this recording. This may be because of "
    "background noise or the microphone, so some of this feedback may not be "
    "fully accurate."
)


def _finalise_pn_feedback(feedback, band, audio_unclear):
    """Code-only PN feedback changes made after the final band is known, so
    they cannot move any score."""
    # Boss: one good word out of 100-200 is not useful, so strengths have
    # no quoted example.
    for item in feedback.get("strengths", []):
        item.pop("quote", None)
    if band is not None and band >= PN_GENERAL_FROM_BAND:
        feedback["strengths"] = [{"point": random.choice(_PN_GENERAL_STRENGTHS)}]
        feedback["improvements"] = [
            {"point": random.choice(_PN_GENERAL_TIPS), "suggestion": ""}
        ]
    if audio_unclear:
        feedback["audio_note"] = PN_AUDIO_NOTE
    return feedback


def _clean_feedback(crit, feedback, transcript, lr_feedback):
    if crit == "GRA":
        feedback = _clean_gra_feedback(feedback, transcript, lr_feedback)
        feedback = _add_gra_next_step(feedback)
        feedback = _use_standard_terms(feedback)
    elif crit == "PN":
        feedback = _clean_pn_feedback(feedback)
    return feedback


# Criteria whose feedback is rewritten when the consistency checks move their
# score by REWRITE_GAP bands or more.
REWRITE_CRITERIA = ("GRA", "PN")
REWRITE_GAP = 1


async def _call_gemini_api_async(criterion, prompt_template, semaphore, **kwargs):
    max_retries = 5
    base_sleep_time = 2

    api_key = current_app.config.get("GEMINI_API_KEY")
    client = genai.Client(api_key=api_key)

    current_app.logger.info(f"--- Starting async call for: {criterion} ---")

    async with semaphore:
        for attempt in range(max_retries):
            try:
                full_prompt = prompt_template.format(**kwargs)

                config = types.GenerateContentConfig(
                    temperature=0.0,
                    top_p=0.0,
                    thinking_config=types.ThinkingConfig(thinking_budget=2048),
                    response_mime_type="application/json",
                    response_schema=GradingResult,
                )

                response = await client.aio.models.generate_content(
                    model="models/gemini-2.5-flash",
                    contents=full_prompt,
                    config=config,
                )

                parsed_result = safe_parse_response(response)

                if not parsed_result or "error" in parsed_result:
                    error_detail = (
                        parsed_result.get("message", "Unknown parsing error")
                        if parsed_result
                        else "Response.parsed was empty"
                    )
                    raise ValueError(
                        f"Failed to get a valid parsed response. Details: {error_detail}"
                    )

                current_app.logger.info(
                    f"--- Successfully parsed response for: {criterion} ---"
                )
                return (
                    criterion,
                    parsed_result.get("score"),
                    parsed_result.get("feedback"),
                )

            except Exception as e:
                current_app.logger.warning(
                    f"--- {criterion} attempt {attempt+1}/{max_retries} failed: {e} ---"
                )
                if attempt < max_retries - 1:
                    jitter = random.uniform(0, 1.5)
                    wait_time = (base_sleep_time * (2**attempt)) + jitter

                    current_app.logger.info(
                        f"Waiting {wait_time:.2f}s before retrying {criterion}..."
                    )
                    await asyncio.sleep(wait_time)
                else:
                    return (
                        criterion,
                        None,
                        {
                            "error": f"AI call for {criterion} failed after {max_retries} retries: {str(e)}"
                        },
                    )

    return criterion, None, {"error": "Max retries exceeded"}


async def _run_grading_process(
    exercise_id,
    essay_title,
    student_response,
    generated_report,
    audio_duration,
    audio_unclear=False,
):
    semaphore = asyncio.Semaphore(2)
    all_exercises = load_json_file("criteria.json")
    if not all_exercises:
        current_app.logger.error("Failed to load criteria.json")
        return {"error": "Failed to load exercise criteria."}

    target_exercise = (
        next(
            (
                ex
                for ex in all_exercises
                if str(ex.get("exerciseID")) == str(exercise_id)
            ),
            None,
        )
        if all_exercises
        else None
    )

    if not target_exercise:
        return {"error": f"Exercise ID '{exercise_id}' not found in criteria.json."}

    # Add graph description to the prompt
    task_prompt = essay_title
    if target_exercise.get("cueCardContent"):
        task_prompt += (
            f"\n\n[IELTS CUE CARD]:\n"
            f"The student was given the following cue card and is expected to address all the points listed:\n"
            f"{target_exercise['cueCardContent']}"
        )

    if "promptTr" not in target_exercise:
        return {
            "error": "Exercise configuration error: 'promptTr' key is missing or invalid in criteria.json."
        }

    if target_exercise["promptTr"] is True:
        criteria_order = ["FC", "PN", "TR", "LR", "GRA"]
        prompt_map = {
            "FC": PROMPT_FC,
            "PN": PROMPT_PN,
            "TR": PROMPT_TR_LO,
            "LR": PROMPT_LR,
            "GRA": PROMPT_GRA,
        }
    else:
        criteria_order = ["FC", "PN", "LR", "GRA"]
        prompt_map = {
            "FC": PROMPT_FC,
            "PN": PROMPT_PN,
            "LR": PROMPT_LR,
            "GRA": PROMPT_GRA,
        }

    # Load rubric data for all criteria
    rubrics_data = load_json_file("rubric.json")
    if not rubrics_data:
        return {"error": "rubric.json not found or is invalid."}

    # Load word count target from criteria.json
    audio_limited = target_exercise.get("AudioLimited")

    # Exercise requirements are given to GA only, for feedback (not scoring).
    exercise_criteria = (
        "\n".join(f"- {c}" for c in target_exercise.get("criteria", []))
        or "not specified"
    )

    # GA only sees the transcript, so tell it how intelligible the speech was.
    # Skip it when alignment collapsed — the figure is then meaningless.
    try:
        report_metadata = json.loads(generated_report)["metadata"]
        intelligibility = (
            None
            if report_metadata.get("alignment_collapsed")
            else report_metadata["clarity_intelligibility_pct"]
        )
    except (ValueError, KeyError, TypeError):
        intelligibility = None

    tasks = []
    kwargs_by_crit = {}
    for criterion in criteria_order:
        base_kwargs = {
            "TASK_PROMPT": task_prompt,
            "STUDENT_RESPONSE": student_response,
            "SPEECH_SUPER_REPORT": generated_report,
            "RUBRIC_CRITERIA": format_rubric_for_prompt(
                rubrics_data.get(criterion, {})
            ),
            "AUDIO_LIMITED": str(audio_limited) if audio_limited else "not specified",
            "AUDIO_DURATION": (
                str(audio_duration) if audio_duration else "not specified"
            ),
            "EXERCISE_CRITERIA": exercise_criteria,
            "INTELLIGIBILITY": (
                f"{intelligibility}%" if intelligibility is not None else "not reliable"
            ),
        }

        kwargs_by_crit[criterion] = base_kwargs
        task = asyncio.create_task(
            _call_gemini_api_async(
                criterion, prompt_map[criterion], semaphore, **base_kwargs
            )
        )
        tasks.append(task)

    current_app.logger.info("Starting concurrent Gemini API calls")
    results = await asyncio.gather(*tasks)
    current_app.logger.info("All Gemini API calls completed")

    failed_criteria = []
    first_error_message = ""

    for crit, score, feedback in results:
        if score is None:
            failed_criteria.append(crit)
            if isinstance(feedback, dict) and "error" in feedback:
                first_error_message = feedback["error"]
            else:
                first_error_message = "Unknown error"

    if failed_criteria:
        error_msg = f"Grading failed for: {', '.join(failed_criteria)}. Details: {first_error_message}"
        current_app.logger.error(error_msg)
        return {"error": error_msg}

    final_output = {
        "IELTS_score": None,
        "CEFR_level": None,
        "band_scores": {},
        "detailed_feedback": {},
    }

    lr_feedback = next((fb for crit, _, fb in results if crit == "LR"), None)
    for crit, score, feedback in results:
        feedback = _clean_feedback(crit, feedback, student_response, lr_feedback)
        final_output["band_scores"][crit] = score
        final_output["detailed_feedback"][crit] = feedback

    # Cross-criteria consistency clamp. Examiners keep FC/LR/GRA/PN within
    # ~1 bands of each other (general-proficiency "halo" effect); a single
    # criterion that diverges much further is almost always a mis-score. Pull
    # any of the four that sits more than CLAMP_TH from the median of the other
    # three back to that boundary, so no one criterion is a lone outlier.
    # PN may not sit ABOVE the median at all: its anchor comes from the speech
    # engine and can run high on its own, while the other three keep ±1.
    CLAMP_TH = 1
    UP_TH = {"PN": 0}
    core = [
        c
        for c in ("FC", "LR", "GRA", "PN")
        if final_output["band_scores"].get(c) is not None
    ]
    if len(core) == 4:
        raw = {c: final_output["band_scores"][c] for c in core}
        for c in core:
            median_others = sorted(raw[o] for o in core if o != c)[1]
            clamped = (
                round(
                    max(
                        median_others - CLAMP_TH,
                        min(median_others + UP_TH.get(c, CLAMP_TH), raw[c]),
                    )
                    * 2
                )
                / 2
            )
            if clamped != raw[c]:
                current_app.logger.info(
                    f"Consistency clamp: {c} {raw[c]} -> {clamped} "
                    f"(median of other criteria = {median_others})"
                )
                final_output["band_scores"][c] = clamped

    # Low-outlier pull-up. Examiners keep the four language criteria close
    # (spread typically <=1); a single criterion scored well below the others
    # is almost always an under-rate (esp. LR/PN). Raise any of FC/LR/GRA/PN
    # that sits more than FLOOR_GAP below the HIGHEST of the four up to
    # (highest - FLOOR_GAP). Only raises, never lowers. Runs AFTER the median
    # clamp (which has already pulled any lone HIGH outlier down toward the
    # consensus, so 'highest' is not itself a spurious outlier).
    FLOOR_GAP = 1
    if len(core) == 4:
        highest = max(final_output["band_scores"][c] for c in core)
        floor = highest - FLOOR_GAP
        for c in core:
            if final_output["band_scores"][c] < floor:
                old = final_output["band_scores"][c]
                current_app.logger.info(
                    f"Low-outlier pull-up: {c} {old} -> {floor} "
                    f"(highest of the four = {highest})"
                )
                final_output["band_scores"][c] = floor

    # The checks above change only the number, so the feedback may still be
    # written for Gemini's own score (e.g. a positive Band 6 summary shown
    # with a 4). When GRA or PN moved by a band or more, ask Gemini to rewrite
    # just the feedback for the final band. The score itself is not touched.
    raw_scores = {crit: score for crit, score, _ in results}
    redo = [
        c
        for c in REWRITE_CRITERIA
        if c in raw_scores
        and abs(final_output["band_scores"][c] - raw_scores[c]) >= REWRITE_GAP
    ]
    if redo:
        rewrites = await asyncio.gather(
            *(
                _call_gemini_api_async(
                    f"{c} feedback rewrite",
                    prompt_map[c] + FEEDBACK_REWRITE_NOTE,
                    semaphore,
                    FINAL_BAND=final_output["band_scores"][c],
                    **kwargs_by_crit[c],
                )
                for c in redo
            )
        )
        for c, (_, score, feedback) in zip(redo, rewrites):
            if score is None:
                current_app.logger.warning(
                    f"Feedback rewrite for {c} failed; keeping the original feedback"
                )
                continue
            current_app.logger.info(
                f"Feedback rewrite: {c} feedback rewritten for Band "
                f"{final_output['band_scores'][c]} (Gemini scored {raw_scores[c]})"
            )
            final_output["detailed_feedback"][c] = _clean_feedback(
                c, feedback, student_response, lr_feedback
            )

    if isinstance(final_output["detailed_feedback"].get("PN"), dict):
        final_output["detailed_feedback"]["PN"] = _finalise_pn_feedback(
            final_output["detailed_feedback"]["PN"],
            final_output["band_scores"].get("PN"),
            audio_unclear,
        )

    # GA (TR) consistency cap — DOWNWARD ONLY. GA measures task achievement
    # (extent, relevance, development), which strong language skills do not
    # guarantee: a short, under-developed answer from a good speaker must keep
    # a low GA, so GA is never pulled UP toward the core-4 (no up-clamp, no
    # floor). But a weak speaker is unlikely to achieve a GA far above their
    # language level, so cap GA at (core-4 median + CLAMP_TH). TR is not fed
    # back into the core-4's own computation.
    if len(core) == 4 and final_output["band_scores"].get("TR") is not None:
        core_sorted = sorted(final_output["band_scores"][c] for c in core)
        core_median = (core_sorted[1] + core_sorted[2]) / 2
        tr_raw = final_output["band_scores"]["TR"]

        tr_cap = round((core_median + CLAMP_TH) * 2) / 2
        if tr_raw > tr_cap:
            current_app.logger.info(
                f"Consistency cap: TR {tr_raw} -> {tr_cap} "
                f"(median of core criteria = {core_median})"
            )
            final_output["band_scores"]["TR"] = tr_cap

    # For a very good GA (8+), soften each improvement as an optional extra.
    # Done in code, not the prompt, so it cannot sway the GA score itself.
    tr_feedback = final_output["detailed_feedback"].get("TR")
    if (final_output["band_scores"].get("TR") or 0) >= 8 and isinstance(
        tr_feedback, dict
    ):
        for item in tr_feedback.get("improvements", []):
            point = item.get("point", "")
            if point and not point.startswith("This is a very good answer"):
                item["point"] = (
                    "This is a very good answer, but " + point[0].lower() + point[1:]
                )

    # Overall IELTS band is the average of the four language criteria only.
    # GA (TR) is scored and shown separately but does not feed the overall.
    scores = [
        final_output["band_scores"][c]
        for c in core
        if final_output["band_scores"].get(c) is not None
    ]
    overall_score = calculate_overall_band(scores)
    final_output["IELTS_score"] = str(overall_score)
    final_output["CEFR_level"] = ielts_to_cefr(overall_score)

    return final_output


@gemini_bp.route("/speaking-ielts-api", methods=["POST"])
@api_key_required
async def evaluate_gemini():
    data = request.get_json()
    exercise_id = data.get("exerciseID")
    essay_title = data.get("essayTitle")
    audio_file_name = data.get("audioFileName")

    if not audio_file_name:
        return (
            jsonify({"error": "Missing 'audioFileName' in the request."}),
            HTTPStatus.BAD_REQUEST,
        )

    if not audio_file_name.lower().endswith(".wav"):
        audio_file_name += ".wav"

    audio_path = "./audio/" + audio_file_name
    current_app.logger.info(f"Audio file to assess: {audio_path}")
    # speech_result = run_azure_assessment(audio_path)
    speech_result = run_speech_super_assessment(audio_path)

    if not speech_result or "error" in speech_result:
        err = (
            speech_result.get("error", "Unknown error")
            if speech_result
            else "Unknown error"
        )
        return (
            jsonify({"error": f"Speech assessment failed: {err}"}),
            HTTPStatus.INTERNAL_SERVER_ERROR,
        )

    # Save the generated report to a JSON file for debugging

    # Pop before the report is serialised: the prompts must not see it.
    audio_warnings = speech_result.pop("audio_warnings", [])
    missing_rate = speech_result.get("metadata", {}).get("phoneme_missing_rate", 0)
    audio_unclear = bool(audio_warnings) or missing_rate >= PN_MISSING_RATE_NOTE
    if audio_unclear:
        current_app.logger.info(
            f"Audio may be unclear: warnings={audio_warnings}, "
            f"missing sounds={missing_rate}%"
        )

    student_response = speech_result.get("metadata", {}).get("full_transcript", "")
    audio_duration = speech_result.get("metadata", {}).get("duration", 0)
    generated_report = json.dumps(
        speech_result, separators=(",", ":"), ensure_ascii=False
    )

    current_app.logger.info(f"Speech recognized: {student_response}")

    if not all(
        [
            exercise_id,
            essay_title,
            student_response,
            generated_report,
            audio_duration is not None,
        ]
    ):
        return (
            jsonify(
                {
                    "error": "Missing 'exerciseID', 'essayTitle', 'studentResponse', 'generatedReport', or 'audioDuration' in the request."
                }
            ),
            HTTPStatus.BAD_REQUEST,
        )

    current_app.logger.info(
        f"Received request for exerciseID: {exercise_id}. Essay length: {len(student_response)}"
    )

    try:
        result = await _run_grading_process(
            exercise_id,
            essay_title,
            student_response,
            generated_report,
            audio_duration,
            audio_unclear=audio_unclear,
        )

        if "error" in result:
            current_app.logger.error(
                f"Grading process failed for {exercise_id}: {result['error']}"
            )
            return jsonify(result), HTTPStatus.INTERNAL_SERVER_ERROR

        return jsonify(result), HTTPStatus.OK

    except Exception as e:
        current_app.logger.error(
            f"Top-level error in endpoint for {exercise_id}: {e}", exc_info=True
        )
        return (
            jsonify({"error": "An internal server error occurred."}),
            HTTPStatus.INTERNAL_SERVER_ERROR,
        )
