"""rules — That Guy's deterministic brain. No network, no excuses.

Serves the user's queue first, then walks a fixed ladder:
define done -> surface blockers -> smallest step -> do/verify -> repeat,
with a periodic "is this still the goal?" gut check.
"""

LADDER_START = [
    ("Write the goal as one done-condition you can check off.",
     "Can't steer without a finish line."),
    ("List every blocker and unknown as one-line notes "
     "(that_guy add \"...\").",
     "Known obstacles beat vague dread."),
    ("Pick the smallest concrete step that shrinks the biggest blocker.",
     "Small steps can't be dodged."),
]

CYCLE = [
    ("Do the last step you were told. Report back honestly: done or skip.",
     "Plans are worthless until executed."),
    ("Verify the last completed step actually moved the goal. done or skip.",
     "Motion isn't progress."),
    ("Cut the next smallest step against the biggest blocker.",
     "Keep the chain unbroken."),
]

GUT_CHECK_EVERY = 8


def decide(ctx: dict) -> dict:
    if ctx["queue"]:
        return {"action": ctx["queue"][0], "why": "It's on your own queue.",
                "from_queue": True}

    resolved = ctx["resolved"]
    if resolved == 0:
        action, why = LADDER_START[0]
    elif resolved < len(LADDER_START):
        action, why = LADDER_START[resolved]
    elif resolved % GUT_CHECK_EVERY == GUT_CHECK_EVERY - 1:
        action, why = ("Re-ask out loud: is this still the goal? "
                       "block, done, or keep going.", "Drift check.")
    else:
        action, why = CYCLE[(resolved - len(LADDER_START)) % len(CYCLE)]

    return {"action": action, "why": why}
