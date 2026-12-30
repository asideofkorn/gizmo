"""Versioned local routing hints. Hints never grant permissions or execute operations."""
import re


HINTS = {
    "tasks": {"task", "tasks", "errand", "errands", "planning"},
    "inventory": {"inventory", "item", "container", "shelf", "movement", "storage"},
    "recipes": {"recipe", "recipes", "cooking", "cook", "ingredient", "ingredients", "oil", "salt", "salted"},
}
# Words that ask to record or change something rather than read it.
WRITE_WORDS = {"add", "record", "log", "track", "note", "put", "moved", "bought", "got", "lent", "loaned",
               "returned", "donated", "sold", "discarded", "threw", "new"}
INVENTORY_CHANGES = {"move", "correct", "correction", "dispose", "lend", "return", "plan"}
FALLBACK = ("If no registered operation fits what the user asked to record, do not refuse or drop it: keep their "
            "words with capture_input and record a pending observation (inventory capture, or capture_observation "
            "linked to the entities), then tell the user what was saved and what is still open.")
ANSWER = ("When the user's words answer a question or depend on context, save the question or context and the answer "
          "together in one input, labelled with who said each. If the question is missing, save the answer anyway "
          "and ask only for the missing piece.")


def planning_query(text):
    return bool(re.search(
        r"\b(?:planning (?:my |our |weekend |today.s |tomorrow.s )?(?:errands|day|weekend)|"
        r"plan (?:my|our|the) (?:day|weekend|errands)|what (?:do|should|can) (?:i|we) "
        r"(?:do|have) (?:next|today|pending|left)|what.s (?:on my list|next))\b",
        (text or "").casefold()))


def task_guidance(task, domain, domains, capabilities, operations):
    tokens = re.findall(r"\w+", (task or "").casefold())
    words = set(tokens)
    requested = (domain or "").strip().casefold()
    utterance = (task or "").casefold().replace("’", "'")
    utterance = re.sub(r"^\s*(?:(?:please|can you|could you|would you)\s+)+", "", utterance)
    lead = re.match(r"\w+", utterance)
    negated = re.search(r"\b(?:do not|don't|never)\s+(?:store|save|capture|record|move|change|use)\b", utterance)
    interrogative = re.match(r"(?:do|did|does|can|could|would|am|are|have|should) (?:i|we|they|there)\b", utterance)
    query = bool(negated or interrogative) or bool(lead and lead.group() in {
        "what", "who", "when", "where", "how", "which", "why", "find", "read",
        "show", "should", "lookup", "retrieve", "search", "get",
    })
    save = bool(words & {"save", "store", "capture", "import", "preserve"})
    raw = save and bool(words & {"exactly", "verbatim", "original", "input", "link", "reel", "url"})
    if not raw and lead and lead.group() in {"save", "store", "capture", "import"}:
        raw = bool(re.match(r"(?:save|store|capture|import) (?:this |the |a )?recipe\b", utterance))
    if requested and requested != "all":
        selected = [requested] if requested in domains or requested == "inputs" else []
    else:
        selected = sorted(d for d in domains if d.casefold() in words or words & HINTS.get(d, set()))
    planning = planning_query(utterance)
    negative_commitment = re.search(r"\b(?:do not|don't|never|no longer) (?:need|have|remind|remember)\b", utterance)
    commitment = not negative_commitment and bool(re.search(r"\b(?:need to|have to|remind me to|remember to)\b", utterance))
    if not requested and (commitment or (planning and not selected)):
        selected = ["tasks"]
    # Capturing an input precedes domain classification; it works in a fresh workspace.
    if raw and not query and not selected and requested in ("", "all", "recipes", "inputs"):
        selected = ["inputs"]
    tools = ["get_context"]
    steps = ["Read the selected workspace and cite its source IDs and revisions. Report a miss explicitly."]
    references = [f"personal/{d}/AGENTS.md" for d in selected if d in {"recipes", "inventory"}]
    if len(selected) > 1:
        status = "ambiguous"
        steps.append("Resolve the intended domain before choosing an operation.")
    elif not selected:
        status = "general" if not words and not requested else "unknown"
        steps.append("Consult the available domains and clarify unsupported or uncertain intent.")
    else:
        status = "matched"
        if selected == ["tasks"]:
            tools += ["list_tasks", "find_tasks"]
            steps.append("For planning, list open tasks (list_tasks with detail='summary') even if the question does not "
                         "name an errand, and read the ones you use with find_tasks(query=<task_id>). "
                         "Cite the source ID and revision. Keep unknown priority and due dates unknown.")
            if not query and not negated and words & {"complete", "completed", "done", "reopen", "finish"}:
                tools.append("set_task_status")
                steps.append("Resolve an exact task ID and clarify multiple candidates before updating status.")
            elif not query and not negated and (commitment or save or words & {"add", "remember", "remind"}):
                tools += ["capture_input", "capture_task"]
                steps.append("Find an existing task first. Preserve new incidental remarks as verbatim input, "
                             "then capture the commitment with its source ID and revision. Keep inventory unchanged.")
        elif not query and (raw or (save and selected == ["inputs"])):
            references.append("skills/capture/SKILL.md")
            tools.extend(("get_capture_skill", "find_input_captures", "capture_input", "get_capture_receipt"))
            steps.append("Read get_capture_skill once in this conversation before the first save.")
            steps.append("Preserve the supplied input verbatim and its source before interpreting or routing it.")
            steps.append("Distinguish a URL reference from retained source text, an excerpt or a summary. "
                         "For a URL, check existing coverage before writing. If requested content is unavailable, "
                         "report what was actually retained. After an ambiguous write, check the original "
                         "operation ID before considering an exact retry.")
            steps.append("Copy the source's own words exactly. Leave out page interface text and counts, keep each "
                         "post's URL and time and the full target of each link, and say in media_note what was left "
                         "out. Keep your commentary out of the input; record it separately.")
        elif selected == ["recipes"]:
            steps.append("Keep source wording, URL and attribution separate from cooking history. "
                         'For writes, use subject=recipe_id and sources=["recipe_id@revision_id"].')
            ongoing = bool(words & {"decided", "decision", "always"}) or bool(
                re.search(r"\b(?:from now on|going forward)\b", utterance))
            if "next time" in utterance:
                # Scope an explicit prospective choice to that cook. A question
                # or a tentative suggestion does not establish a decision.
                ongoing = ongoing or bool(re.match(
                    r"(?:use|try|keep|make|add|reduce|omit|skip|i will|i'll)\b", utterance))
            one_cook = bool(words & {"cooked", "used", "added", "salted", "substituted", "deviation"}) or bool(
                re.search(r"\bi put in\b", utterance))
            if not query and ongoing and one_cook:
                status = "ambiguous"
                steps.append("Separate the reported cook from any continuing decision before recording either.")
            elif not query and ongoing:
                tools.append("record_decision")
                steps.append("Record a continuing choice only when supported by an explicit decision.")
            elif not query and one_cook:
                tools.append("capture_observation")
                steps.append("Attribute this to one cooking occurrence and keep the canonical recipe unchanged.")
        elif selected == ["inventory"]:
            steps.append("Resolve the item and its effective location. Clarify ambiguous candidates.")
            if not query and not negated and words & (INVENTORY_CHANGES | WRITE_WORDS | {"save", "store"}) \
                    and "inventory" in operations:
                tools += ["propose_operation", "execute_operation"]
                steps.append("Choose the inventory operation that fits; when you are unsure which item it is or "
                             "whether it is new, use capture (a pending observation) and reconcile it later.")
                steps.append("Preview the registered operation and verify the revision. Execution requires "
                             "explicit confirmation, saved with capture_input(trust='trusted') and cited in approval_sources, "
                             "and an authorized connection.")
    if status in ("matched", "unknown") and not query and not negated and (save or words & WRITE_WORDS) \
            and "capture_input" in capabilities:
        steps.append(FALLBACK)
    allowed = [tool for tool in tools if tool in capabilities]
    if "capture_input" in allowed or (not query and not negated and (save or words & WRITE_WORDS)
                                      and "capture_input" in capabilities):
        steps.append(ANSWER)
    if "capture_input" not in capabilities:
        steps.append("This connection is read-only.")
    return {"version": 1, "status": status, "domains": selected, "references": references,
            "steps": steps, "suggested_tools": allowed, "reference_location": "implementation checkout; steps are provided inline"}
