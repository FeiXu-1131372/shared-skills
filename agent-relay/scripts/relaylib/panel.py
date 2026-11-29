"""panel: several independent agents, from different labs, on one hard question."""
import datetime as dt
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .runners import EFFORTS
from .util import HOME, KINDS, die, log, now, short

PANEL_R1 = """[agent-relay panel "{topic}", round 1 of {rounds}: independent analysis. You are Party {label}, one of {n} \
reviewers, each a different AI model. You will see the others' answers only in round 2, so give your own view and do \
not hedge toward a consensus.]

{brief}

Work read-only: read whatever code and documents you need, but change nothing. Answer in this structure:
1. Recommendation: what you would decide, in a few sentences.
2. Reasons: each tied to evidence you checked (file:line, command output, documentation). Mark anything you did not \
check as an assumption.
3. Pre-mortem: suppose your recommendation was adopted and failed expensively a year from now. Give the three likeliest \
causes.
4. What would change your mind: the observation or experiment that would make you decide differently.
5. Questions for the owner that your answer depends on."""

PANEL_RN = """[agent-relay panel "{topic}", round {r} of {rounds}: cross-examination. You are still Party {label}. Here \
are the other parties' latest answers, labelled by letter only.]

{others}

Answer in this structure:
1. Disagreements: for each other party, the claim you think is most wrong, and why. Check it against the code or \
documents where you can, and say whether you checked.
2. What they found that you missed.
3. Your position now: keep, change or narrow it, and say what moved you. Do not converge only to agree: a well-argued \
minority view is worth more than a weak consensus.
4. Open points: what only an experiment or the owner can settle, each with the cheapest test that would settle it."""

PANEL_MOD = """[agent-relay panel "{topic}": moderator. {n} independent AI reviewers (Parties {labels}) answered the \
brief below in {rounds} round(s). Do not add a design of your own and do not vote: report what the panel established. \
You may read the code and documents to check a disputed claim, but change nothing.]

=== Brief ===
{brief}

{transcript}

Write the synthesis:
1. Agreed: points every party holds, with the evidence behind them.
2. Disputed: each disagreement, the best argument on each side, and whose evidence is stronger (checked or assumed).
3. Single-source claims: important claims made by only one party, which must be verified before anyone relies on them.
4. Options: the realistic decisions, each with its main risk and its cost of reversal.
5. Next steps: the cheapest experiments to run before deciding, and the questions only the owner can answer."""


def parse_party(spec):
    kind, model, effort = (spec.split(":") + ["", ""])[:3]
    if kind not in KINDS:
        die(f"party {spec!r}: the kind must be one of {', '.join(KINDS)} (form kind[:model[:effort]])")
    if effort and effort not in EFFORTS:
        die(f"party {spec!r}: effort must be one of {', '.join(EFFORTS)}")
    return kind, model or None, effort or None


def cmd_panel(a, sender, run_turn):
    """run_turn(alias, kind, cwd, text, model, effort, access, timeout) -> (code, sid, reply, stats, err); it registers
    the alias and keeps a warm worker where the harness has one, so round 2 skips the start-up."""
    brief = Path(a.brief).read_text(encoding="utf-8").strip()
    if not brief:
        die("the brief is empty")
    topic = a.topic or short(next((l.strip("# ") for l in brief.splitlines() if l.strip()), "panel"), 80)
    specs = [parse_party(s) for s in a.party]
    if not 2 <= len(specs) <= 6:
        die("a panel takes 2 to 6 --party entries")
    cwd = Path(a.cwd).resolve()
    if not cwd.is_dir():
        die(f"no such folder: {cwd}")
    tag = f"panel{dt.datetime.now():%d%H%M%S}"
    ps = [{"label": "ABCDEF"[i], "kind": k, "model": m, "effort": e, "alias": f"{tag}-{'ABCDEF'[i]}",
           "answers": [], "ok": True} for i, (k, m, e) in enumerate(specs)]
    slug = re.sub(r"[^A-Za-z0-9]+", "-", topic.lower()).strip("-")[:40] or "panel"
    out = Path(a.out).resolve() if a.out else HOME / "panels" / f"{tag}-{slug}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    who = "\n".join(f"- Party {p['label']}: {p['kind']} {p['model'] or '(default model)'}"
                    f"{' ' + p['effort'] if p['effort'] else ''}, alias {p['alias']}" for p in ps)
    out.write_text(f"# Panel: {topic}\n\nStarted {now()} by {sender}, in {cwd}. {a.rounds} round(s); parties work "
                   f"read-only and see each other only by letter.\n\n{who}\n\n## Brief\n\n{brief}\n", encoding="utf-8")

    def turn(p, text):
        code, sid, reply, stats, err = run_turn(p["alias"], p["kind"], cwd, text, p["model"], p["effort"], "read", a.timeout)
        log("panel", sender, p["alias"], f"{p['kind']} {sid}", text, reply, stats)
        return code == 0 and bool((reply or "").strip()), (reply or "").strip(), stats, err

    for r in range(1, a.rounds + 1):
        live = [p for p in ps if p["ok"]]
        if len(live) < 2:
            print(f"relay: only {len(live)} party left; stopping before round {r}")
            break
        texts = {}
        for p in live:
            if r == 1:
                texts[p["label"]] = PANEL_R1.format(topic=topic, rounds=a.rounds, label=p["label"], n=len(ps), brief=brief)
            else:
                others = "\n\n".join(f"=== Party {q['label']} (round {r - 1}) ===\n{q['answers'][-1]}"
                                     for q in live if q is not p)
                texts[p["label"]] = PANEL_RN.format(topic=topic, r=r, rounds=a.rounds, label=p["label"], others=others)
        print(f"round {r}: {', '.join(p['label'] + '=' + p['kind'] for p in live)} ...", flush=True)
        with ThreadPoolExecutor(max_workers=len(live)) as pool:
            results = list(pool.map(lambda p: (p, turn(p, texts[p["label"]])), live))
        section = [f"\n## Round {r}\n"]
        for p, (ok, reply, stats, err) in results:
            if ok:
                p["answers"].append(reply)
            else:
                p["ok"] = False
            section.append(f"### Party {p['label']} ({p['kind']} {p['model'] or ''}; {stats})\n\n"
                           f"{reply if ok else '(no answer: ' + short(err or reply or 'empty reply', 500) + ')'}\n")
            print(f"  Party {p['label']} ({p['kind']}): {'answered' if ok else 'FAILED'}; {stats}", flush=True)
        with out.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(section))
    done = [p for p in ps if p["answers"]]
    if a.moderator and len(done) >= 2:
        k, m, e = parse_party(a.moderator)
        transcript = "\n\n".join(f"=== Party {p['label']}, round {i + 1} ===\n{ans}"
                                 for p in done for i, ans in enumerate(p["answers"]))
        mod = {"label": "M", "kind": k, "model": m, "effort": e, "alias": f"{tag}-M"}
        print(f"moderator ({k}) ...", flush=True)
        ok, reply, stats, err = turn(mod, PANEL_MOD.format(topic=topic, n=len(done), rounds=a.rounds,
                                                           labels=", ".join(p["label"] for p in done),
                                                           brief=brief, transcript=transcript))
        with out.open("a", encoding="utf-8") as fh:
            fh.write(f"\n## Moderator synthesis ({k} {m or ''}; {stats})\n\n"
                     f"{reply if ok else '(failed: ' + short(err or 'empty reply', 500) + ')'}\n")
        print(f"  moderator: {'done' if ok else 'FAILED'}; {stats}")
    print(f"Transcript: {out}")
    print("Each party stays registered under its alias for follow-ups with `send`.")
    print("Read it in full, check every claim you will rely on, and give the owner the decision with the evidence.")
    return 0 if len(done) >= 2 else 5
