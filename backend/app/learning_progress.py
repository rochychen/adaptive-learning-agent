FOUNDATION = "foundation"
INTERMEDIATE = "intermediate"
CHALLENGE = "challenge"
NEXT_TIER = {FOUNDATION: INTERMEDIATE, INTERMEDIATE: CHALLENGE}
BASE_SCORE = 50_000_000
MIN_EVIDENCE = 3
ADVANCE_SCORE = 80_000_000


def _summary(score, count, difficulty):
    if count < MIN_EVIDENCE:
        focus = "diagnostic"
    elif score < BASE_SCORE:
        focus = "foundation_review"
    else:
        focus = "practice"
    return {
        "mastery": score / 100_000_000 if count >= MIN_EVIDENCE else None,
        "evidence_count": count,
        "next_difficulty": difficulty,
        "next_focus": focus,
    }


def read_plan(connection, goal_id, document_id):
    row = connection.execute(
        """SELECT score_units, evidence_count, difficulty FROM mastery
           WHERE goal_id = %s AND document_id = %s""",
        (goal_id, document_id),
    ).fetchone()
    if row is None:
        return _summary(BASE_SCORE, 0, FOUNDATION)
    return _summary(row["score_units"], row["evidence_count"], row["difficulty"])


def select_questions(connection, goal_id, document_id, bank, *, limit=3):
    seen = {
        row["question_id"] for row in connection.execute(
            "SELECT question_id FROM mastery_evidence WHERE goal_id = %s AND document_id = %s",
            (goal_id, document_id),
        )
    }
    selected = sorted(bank, key=lambda question: question["id"] in seen)[:limit]
    return selected, sum(question["id"] not in seen for question in selected)


def apply_evidence(connection, goal_id, document_id, attempt_id, difficulty, graded):
    scope = (goal_id, document_id)
    connection.execute(
        """INSERT INTO mastery (goal_id, document_id, score_units, evidence_count)
           VALUES (%s, %s, %s, 0) ON CONFLICT (goal_id, document_id) DO NOTHING""",
        (*scope, BASE_SCORE),
    )
    row = connection.execute(
        """SELECT score_units, evidence_count, difficulty FROM mastery
           WHERE goal_id = %s AND document_id = %s FOR UPDATE""",
        scope,
    ).fetchone()
    score, count, current = row["score_units"], row["evidence_count"], row["difficulty"]
    fresh = 0
    for item in graded:
        # 同一学习目标和资料下，每道题只作为一次掌握度证据。
        recorded = connection.execute(
            """INSERT INTO mastery_evidence (goal_id, document_id, question_id, attempt_id, difficulty)
               VALUES (%s, %s, %s, %s, %s) ON CONFLICT (goal_id, document_id, question_id) DO NOTHING""",
            (*scope, item["question_id"], attempt_id, difficulty),
        )
        if recorded.rowcount:
            score = (4 * score + 2) // 5 + (20_000_000 if item["correct"] else 0)
            fresh += 1
    count += fresh
    next_tier = current
    if fresh:
        if count < MIN_EVIDENCE or score < BASE_SCORE:
            next_tier = FOUNDATION
        elif score >= ADVANCE_SCORE and current == difficulty and current in NEXT_TIER:
            # 达到掌握度阈值后，还需要积累足够的当前难度作答证据才能升级。
            tier_count = connection.execute(
                """SELECT count(*) AS n FROM mastery_evidence
                   WHERE goal_id = %s AND document_id = %s AND difficulty = %s""",
                (*scope, current),
            ).fetchone()["n"]
            if tier_count >= MIN_EVIDENCE:
                next_tier = NEXT_TIER[current]
        connection.execute(
            """UPDATE mastery SET score_units = %s, evidence_count = %s, difficulty = %s
               WHERE goal_id = %s AND document_id = %s""",
            (score, count, next_tier, *scope),
        )
    return {
        **_summary(score, count, next_tier),
        "new_evidence": fresh,
        "advanced": next_tier == NEXT_TIER.get(current) and next_tier != current,
    }
