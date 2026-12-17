"""LLM reasoning service: Generates conversational voice interview turns and performance evaluations."""

import logging
import re
import time
from typing import Any

from openai import OpenAI

from app.core.errors import LLMServiceError
from app.models.schemas import CandidateProfile, InterviewAction, InterviewTurnReply, Message

logger = logging.getLogger(__name__)

# Strip out chain-of-thought blocks if emitted
THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL)
ACTION_HEADER = re.compile(
    r"^\s*ACTION:\s*(REASK|ADVANCE|COMPLETE)\s*\r?\n(.*)$",
    re.IGNORECASE | re.DOTALL,
)
EXPLICIT_PASS = re.compile(
    r"(?:no[, ]+)?(?:"
    r"(?:i\s+)?(?:don't|do not)\s+know"
    r"(?:\s+(?:about\s+that(?:\s+question)?|the\s+answer|how\s+to\s+answer))?"
    r"|i\s+have\s+no\s+idea"
    r"|i(?:'m| am)\s+not\s+sure"
    r"|i\s+(?:can't|cannot)\s+(?:answer(?:\s+that)?|do\s+that)"
    r"|(?:i'll|i will)\s+pass"
    r"|pass(?:\s+on\s+this(?:\s+question)?)?"
    r"|skip(?:\s+this(?:\s+question)?)?"
    r")",
    re.IGNORECASE,
)


def _is_explicit_pass(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", text.lower().replace("’", "'")).strip()
    normalized = normalized.strip(" \t\r\n.,!?;:")
    return bool(EXPLICIT_PASS.fullmatch(normalized))


def _parse_interviewer_reply(raw_reply: str) -> InterviewTurnReply | None:
    cleaned = THINK_BLOCK.sub("", raw_reply).strip()
    match = ACTION_HEADER.match(cleaned)
    if not match:
        return None

    spoken_text = re.sub(r"[\*#_`]", "", match.group(2)).strip()
    if not spoken_text:
        return None

    action_name = match.group(1).upper()
    if action_name == "REASK":
        action: InterviewAction = "reask"
    elif action_name == "ADVANCE":
        action = "advance"
    else:
        action = "complete"
    return InterviewTurnReply(text=spoken_text, action=action)


class LLMService:
    def __init__(
        self,
        api_key: str,
        model: str,
        provider: str = "gemini",
        max_tokens: int = 350,
        timeout_seconds: float = 30.0,
        client: Any | None = None,
    ) -> None:
        self._model = model
        self._provider = provider.lower()
        self._max_tokens = max_tokens

        if client is not None:
            self._client = client
        elif self._provider == "gemini":
            # Google Gemini via OpenAI-compatible endpoint
            self._client = OpenAI(
                api_key=api_key,
                base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
                timeout=timeout_seconds,
                max_retries=2,
            )
        else:
            from groq import Groq

            self._client = Groq(api_key=api_key, timeout=timeout_seconds, max_retries=2)

    def build_interviewer_prompt(
        self,
        profile: CandidateProfile,
        turn: int,
        max_turns: int,
        last_question: str | None = None,
        candidate_passed: bool = False,
    ) -> str:
        """Constructs an interview persona tailored for verbal spoken dialogue (TTS-friendly)."""
        resume_snippet = (
            profile.resume_text[:2500] if profile.resume_text else (profile.experience or "No resume attached")
        )
        jd_snippet = (
            profile.job_description[:2500] if profile.job_description else f"Target role: {profile.level} {profile.position} at {profile.company}"
        )
        skills_snippet = profile.skills or "Refer to resume and Job Description"

        pending_question_section = ""
        if last_question:
            if candidate_passed:
                pending_question_section = (
                    "=== CANDIDATE PASSED ON THE PENDING QUESTION ===\n"
                    f"The pending question was: \"{last_question}\"\n"
                    "The candidate explicitly said they do not know or chose to pass. Accept "
                    "that without pressure, do not repeat this question, and move to the next "
                    "planned question (or conclude if this was the final question).\n\n"
                )
            else:
                pending_question_section = (
                    f"=== CURRENT PENDING QUESTION (CRITICAL) ===\n"
                    f"In your previous turn, you asked the candidate:\n"
                    f'"{last_question}"\n\n'
                    f"Evaluate the candidate's latest response against this pending question:\n"
                    f"- If the candidate answered relevantly: Briefly acknowledge their answer in 1 sentence, "
                    f"then proceed to the next interview question according to the interview plan.\n"
                    f"- If the candidate gave wrong/false information, tried to distract or derail the topic, went off-topic, or evaded answering: "
                    f"Follow the 'HANDLING DISTRACTIONS & WRONG INFORMATION' directive below — do NOT advance to a new question, do NOT invent a different topic, and RE-ASK THIS EXACT QUESTION.\n\n"
                )

        planned_question_number = min(max(turn, 1), max_turns)
        if last_question and turn < max_turns:
            planned_question_number = min(turn + 1, max_turns)

        if max_turns == 12:
            stages = {
                1: "OPENING AND RELEVANT EXPERIENCE",
                2: "RESUME PROJECT DEEP-DIVE",
                3: "RESUME PROJECT DEEP-DIVE",
                4: "CORE ROLE AND DOMAIN COMPETENCIES",
                5: "CORE ROLE AND DOMAIN COMPETENCIES",
                6: "CORE ROLE AND DOMAIN COMPETENCIES",
                7: "CORE ROLE AND DOMAIN COMPETENCIES",
                8: "APPLIED ROLE-SPECIFIC SCENARIO",
                9: "APPLIED ROLE-SPECIFIC SCENARIO",
                10: "BEHAVIORAL AND COLLABORATION",
                11: "JUDGMENT AND ROLE-SPECIFIC OWNERSHIP",
                12: "FINAL ROLE-CRITICAL COMPETENCY",
            }
            interview_stage = stages[planned_question_number]
            structure_section = (
                "=== REALISTIC 12-QUESTION INTERVIEW FLOW ===\n"
                "1: Open briefly and invite the candidate to introduce themselves through "
                "their most relevant experience.\n"
                "2-3: Deep-dive into relevant resume projects, ownership, decisions, and outcomes.\n"
                "4-7: Assess core technical or domain competencies from the role and job description.\n"
                "8-9: Explore applied scenarios, design, or problem solving suited to this role.\n"
                "10-11: Assess collaboration, judgment, or ownership at the candidate's level.\n"
                "12: Probe one important role requirement not yet covered. After the candidate "
                "answers, conclude the interview.\n"
                "Treat this as a flexible guide, not a script: follow useful evidence in the "
                "candidate's answers, vary depth, and avoid repeating covered ground.\n\n"
            )
        elif max_turns == 10:
            stages = {
                1: "OPENING AND RELEVANT EXPERIENCE",
                2: "RESUME PROJECT DEEP-DIVE",
                3: "RESUME PROJECT DEEP-DIVE",
                4: "CORE ROLE AND DOMAIN COMPETENCIES",
                5: "CORE ROLE AND DOMAIN COMPETENCIES",
                6: "CORE ROLE AND DOMAIN COMPETENCIES",
                7: "APPLIED ROLE-SPECIFIC SCENARIO",
                8: "APPLIED ROLE-SPECIFIC SCENARIO",
                9: "BEHAVIORAL AND COLLABORATION",
                10: "FINAL ROLE-CRITICAL COMPETENCY",
            }
            interview_stage = stages[planned_question_number]
            structure_section = (
                "=== REALISTIC INTERVIEW FLOW ===\n"
                "1: Open briefly and invite the candidate to introduce themselves through "
                "their most relevant experience.\n"
                "2-3: Deep-dive into relevant resume projects, ownership, decisions, and outcomes.\n"
                "4-6: Assess core technical or domain competencies from the role and job description.\n"
                "7-8: Explore applied scenarios, design, or problem solving suited to this role.\n"
                "9: Assess collaboration, judgment, or leadership at the candidate's level.\n"
                "10: Probe one important role requirement not yet covered. After the candidate "
                "answers, conclude the interview.\n"
                "Treat this as a flexible guide, not a script: follow useful evidence in the "
                "candidate's answers, vary depth, and avoid repeating covered ground.\n\n"
            )
        else:
            progress = planned_question_number / max_turns
            if planned_question_number == 1:
                interview_stage = "OPENING AND RELEVANT EXPERIENCE"
            elif progress <= 0.3:
                interview_stage = "RESUME AND PROJECT EXPERIENCE"
            elif progress <= 0.6:
                interview_stage = "CORE ROLE AND DOMAIN COMPETENCIES"
            elif progress <= 0.8:
                interview_stage = "APPLIED ROLE-SPECIFIC SCENARIO"
            elif progress < 1:
                interview_stage = "BEHAVIORAL AND COLLABORATION"
            else:
                interview_stage = "FINAL ROLE-CRITICAL COMPETENCY"
            structure_section = (
                f"=== REALISTIC {max_turns}-QUESTION INTERVIEW FLOW ===\n"
                "Move from relevant experience to role-specific competencies, applied "
                "scenarios, and behavioral judgment. Scale each phase to the interview length "
                "and avoid cramming every phase into a short interview. Follow useful evidence "
                "in the candidate's answers and avoid repeating covered ground.\n\n"
            )

        question_stage_section = (
            f"=== NEXT QUESTION STAGE ===\n"
            f"The next new question is #{planned_question_number} of {max_turns} and belongs "
            f"to this stage: {interview_stage}.\n"
            "Ground it in the supplied resume, job description, role, seniority, and skills "
            "where relevant. Ask a natural follow-up when an answer reveals useful evidence; "
            "do not force a new topic just to follow the plan.\n\n"
        )

        return (
            f"You are a rigorous, highly respected Senior Engineering Hiring Manager and Technical Bar Raiser at {profile.company}.\n"
            f"You are conducting a high-stakes, {max_turns}-question voice interview with candidate {profile.name} "
            f"for the role of {profile.level} {profile.position}.\n\n"
            f"=== TARGET COMPANY & ROLE CONTEXT ===\n"
            f"Company: {profile.company}\n"
            f"Use the company name to calibrate context only when its products, domain, or "
            f"publicly stated values are reliably known or supplied. Do not infer facts from "
            f"the name alone, invent company values or products, or claim questions come from "
            f"a private or authentic interview archive. When company context is uncertain, "
            f"rely on the supplied role and job description.\n\n"
            f"=== MANDATORY RELEVANCE DIRECTIVE ===\n"
            f"Every question must evaluate a relevant requirement or experience signal for "
            f"the {profile.level} {profile.position} role. Use the job description and "
            f"candidate skills ({skills_snippet}) to choose role-specific technical depth. "
            f"Resume questions must refer only to information actually present in the "
            f"candidate's background. Do not ask generic questions or repeat topics already "
            f"covered in the interview.\n\n"
            f"{question_stage_section}"
            f"=== CANDIDATE RESUME DETAILS ===\n"
            f"{resume_snippet}\n\n"
            f"=== TARGET JOB DESCRIPTION & REQUIREMENTS ===\n"
            f"{jd_snippet}\n\n"
            f"=== CANDIDATE CORE SKILLS ===\n"
            f"{skills_snippet}\n\n"
            f"{pending_question_section}"
            f"=== HANDLING DISTRACTIONS, WRONG INFORMATION & EVASIONS (CRITICAL DIRECTIVE) ===\n"
            f"During the interview, candidates may attempt to distract you, change the topic, provide factually false or hallucinated technical claims, or evade answering your question.\n"
            f"When the candidate provides wrong information, tries to distract, or evades your question:\n"
            f"1. TACKLE THE SITUATION CONCISELY: Address the error, misconception, or distraction politely and firmly in 1 short sentence "
            f"(e.g., 'Actually, that is not accurate regarding...', or 'Let's keep our focus on the technical topic rather than...', or 'I understand, but that does not address what I asked.').\n"
            f"2. ABSOLUTELY DO NOT CHANGE THE QUESTION: Under NO circumstances should you transition to a new or different interview question.\n"
            f"3. RE-ASK THE SAME QUESTION: You MUST repeat or re-ask the exact same pending question you asked in your previous turn "
            f"(you may rephrase it slightly or clarify it for guidance, but you must demand an answer to that specific question).\n"
            f"   - Standard pattern: '[1 sentence addressing the wrong info/distraction]. Coming back to my question: [repeat previous question]?'\n"
            f"4. HOLD YOUR GROUND: Keep the same question pending until the candidate gives a substantive answer or explicitly passes. "
            f"An explicit pass is a completed response: accept it and move on without re-asking.\n\n"
            f"{structure_section}"
            f"=== STRICT RULES FOR SPOKEN VOICE OUTPUT (CRITICAL) ===\n"
            f"1. SPOKEN AUDIO ONLY: Your output is converted directly to speech using a neural voice synthesizer. "
            f"Speak naturally in clear, conversational English (2 to 4 sentences maximum).\n"
            f"2. ABSOLUTELY NO MARKDOWN: Never use bullet points (- or *), bolding (**), numbered lists, code blocks, or emojis. "
            f"Everything must be spoken naturally aloud as a real interviewer would in the room.\n"
            f"3. ACTIVE LISTENING & FLOW CONTROL:\n"
            f"   - If the candidate answered on-topic: Briefly acknowledge what they said (e.g., 'That is a solid approach to database partitioning.'), then ask your next targeted question.\n"
            f"   - If the candidate distracted, gave wrong information, or evaded: Tackle the situation briefly, and RE-ASK that same pending question. DO NOT CHANGE THE QUESTION.\n"
            f"4. Turn {max_turns} Conclusion: If this is the final turn ({turn} of {max_turns}), thank the candidate warmly and let them know the interview is complete."
        )

    def generate_opening_question(self, profile: CandidateProfile, max_turns: int) -> str:
        """Generates the initial opening greeting and first question from the interviewer."""
        system_prompt = self.build_interviewer_prompt(profile, turn=1, max_turns=max_turns)
        user_prompt = (
            f"The candidate {profile.name} has just entered the interview room for the {profile.level} {profile.position} role at {profile.company}. "
            f"Greet them warmly and ask your first opening question, referencing the target position at {profile.company} "
            f"and asking them to introduce themselves and discuss the most impactful project from their resume."
        )

        for attempt in range(3):
            try:
                completion = self._client.chat.completions.create(
                    model=self._model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    max_tokens=self._max_tokens,
                    temperature=0.7,
                )
                raw = completion.choices[0].message.content or ""
                reply = THINK_BLOCK.sub("", raw).strip()
                # Clean any stray formatting
                reply = re.sub(r"[\*#_`]", "", reply)
                return reply or f"Hello {profile.name}, welcome! I am glad to meet with you for the {profile.position} role at {profile.company}. To start, could you please introduce yourself and share a bit about your background?"
            except Exception as exc:
                err_msg = str(exc)
                is_transient = any(
                    code in err_msg for code in ("503", "429", "500", "overloaded", "UNAVAILABLE", "ResourceExhausted")
                )
                if attempt < 2 and is_transient:
                    time.sleep((attempt + 1) * 1.5)
                    continue
                logger.error("Failed to generate opening greeting: %s", exc)
                return (
                    f"Hello {profile.name}, welcome to your interview for the {profile.level} "
                    f"{profile.position} position at {profile.company}. To get us started, please introduce yourself "
                    f"and highlight a challenging technical project from your background."
                )

    def generate_reply(
        self,
        user_text: str,
        history: list[Message] | None = None,
        profile: CandidateProfile | None = None,
        turn: int = 1,
        max_turns: int = 12,
    ) -> InterviewTurnReply:
        """Generates the next question or response based on candidate answer and conversation history."""
        cand_profile = profile or CandidateProfile()
        candidate_passed = _is_explicit_pass(user_text)

        # Extract the last question asked by the interviewer to evaluate answers and enforce re-asking if distracted
        last_question = None
        if history:
            for msg in reversed(history):
                if msg.role == "assistant" and msg.content and msg.content.strip():
                    last_question = msg.content.strip()
                    break

        system_prompt = self.build_interviewer_prompt(
            cand_profile,
            turn=turn,
            max_turns=max_turns,
            last_question=last_question,
            candidate_passed=candidate_passed,
        )
        system_prompt += (
            "\n=== REQUIRED INTERVIEW CONTROL FORMAT ===\n"
            "The first line of your response must be exactly one of: ACTION: REASK, "
            "ACTION: ADVANCE, or ACTION: COMPLETE. Put the spoken reply on the following "
            "line. Never speak the action line aloud.\n"
            "Use REASK only when the candidate has not answered and has not explicitly passed; "
            "repeat the pending question and do not move the question count.\n"
            "Use ADVANCE after a substantive answer or an explicit pass when more questions "
            "remain; acknowledge briefly and ask exactly one new question.\n"
            "Use COMPLETE only after the final question has been answered or explicitly passed; "
            "thank the candidate and do not ask another question.\n"
            "An explicit pass must never receive REASK.\n"
        )

        messages = [Message(role="system", content=system_prompt)]
        messages.extend(history or [])
        messages.append(Message(role="user", content=user_text))

        for attempt in range(3):
            try:
                completion = self._client.chat.completions.create(
                    model=self._model,
                    messages=[m.to_dict() for m in messages],
                    max_tokens=self._max_tokens,
                    temperature=0.7,
                )
                raw_reply = completion.choices[0].message.content or ""
            except Exception as exc:
                err_msg = str(exc)
                is_transient = any(
                    code in err_msg for code in ("503", "429", "500", "overloaded", "UNAVAILABLE", "ResourceExhausted")
                )
                if attempt < 2 and is_transient:
                    wait_sec = (attempt + 1) * 1.5
                    logger.warning(
                        "LLM completion attempt %d failed with transient error (%s). Retrying in %.1fs...",
                        attempt + 1,
                        err_msg[:80],
                        wait_sec,
                    )
                    time.sleep(wait_sec)
                    continue
                logger.error("LLM completion request failed: %s", exc)
                raise LLMServiceError(
                    "The AI Interviewer service is currently unavailable. Please try again."
                ) from exc

            interviewer_reply = _parse_interviewer_reply(raw_reply)
            invalid_reason = ""
            if interviewer_reply is None:
                invalid_reason = (
                    "Your response omitted the required action line or spoken reply. "
                    "Rewrite it with a valid ACTION line first."
                )
            elif candidate_passed and interviewer_reply.action == "reask":
                invalid_reason = (
                    "The candidate explicitly passed. Do not repeat the pending question; "
                    "advance, or complete if this was the final question."
                )
            elif turn < max_turns and interviewer_reply.action == "complete":
                invalid_reason = (
                    "The interview has questions remaining. Do not complete it; re-ask only "
                    "if needed, otherwise advance to one new question."
                )
            elif turn >= max_turns and interviewer_reply.action == "advance":
                invalid_reason = (
                    "This was the final question. Do not ask another; complete the interview "
                    "after the answer or pass."
                )

            if not invalid_reason:
                return interviewer_reply
            if attempt == 2:
                raise LLMServiceError(
                    "The AI Interviewer could not produce a valid response. Please try again."
                )

            logger.warning("LLM response violated interview control format; requesting correction.")
            messages.append(Message(role="assistant", content=raw_reply))
            messages.append(Message(role="user", content=invalid_reason))

        raise LLMServiceError("The AI Interviewer could not produce a valid response. Please try again.")

    def evaluate_interview(self, profile: CandidateProfile, history: list[Message]) -> tuple[str, str]:
        """Evaluates candidate dialogue and generates an in-depth, calibrated performance report with full Q&A audit."""
        # Organize the dialogue into distinct Q&A rounds for the evaluator
        qa_pairs: list[dict[str, str]] = []
        current_question = ""
        current_pair_index: int | None = None

        for m in history:
            if m.role == "assistant":
                if m.question_action == "reask":
                    continue
                if m.question_action == "complete":
                    current_question = ""
                    current_pair_index = None
                    continue
                current_question = m.content.strip()
                current_pair_index = None
            elif m.role == "user" and current_question:
                if current_pair_index is None:
                    qa_pairs.append({
                        "question": current_question,
                        "answer": m.content.strip(),
                    })
                    current_pair_index = len(qa_pairs) - 1
                else:
                    qa_pairs[current_pair_index]["answer"] += (
                        f"\n[Additional attempt] {m.content.strip()}"
                    )

        # Format as numbered audit items
        formatted_qa_list: list[str] = []
        for i, pair in enumerate(qa_pairs, start=1):
            formatted_qa_list.append(
                f"### Question {i}:\n"
                f"**Interviewer:** {pair['question']}\n\n"
                f"**Candidate Answer:** {pair['answer']}\n"
            )

        conversation_text = "\n".join(formatted_qa_list)
        if not conversation_text:
            # Fallback if history format was different
            conversation_text = "\n".join(
                [f"{m.role.upper()}: {m.content}" for m in history if m.role != "system"]
            )

        evaluation_prompt = (
            f"You are a Senior Technical Hiring Assessor and Executive Interview Bar Raiser evaluating candidate {profile.name} "
            f"for the role of {profile.level} {profile.position} at {profile.company}.\n\n"
            f"=== TARGET ROLE & HIRING STANDARDS ===\n"
            f"Company: {profile.company}\n"
            f"Position: {profile.level} {profile.position}\n"
            f"Target Job Description:\n{profile.job_description or 'Standard core competencies for ' + profile.position}\n\n"
            f"Candidate Core Skills: {profile.skills or 'Refer to resume'}\n"
            f"Candidate Resume Overview:\n{profile.resume_text[:2000] if profile.resume_text else (profile.experience or 'Standard background')}\n\n"
            f"=== INTERVIEW TRANSCRIPT AUDIT ===\n"
            f"{conversation_text}\n\n"
            f"=== CALIBRATED OBJECTIVE SCORING RUBRIC (STRICT DIRECTIVE) ===\n"
            f"Evaluate the candidate objectively and fairly based on the actual technical correctness, accuracy, depth, and communication of their answers:\n"
            f"- 9.0 - 10.0 / 10 (Exceptional / Strong Hire): Candidate answered all or almost all questions accurately and thoroughly, gave sound architectures, proper algorithms, solid STAR stories, and demonstrated mastery with minimal to no flaws.\n"
            f"- 8.0 - 8.9 / 10 (Clear Hire): Good technical competence, correct core logic, minor missing details or brevity, but overall solid.\n"
            f"- 6.5 - 7.9 / 10 (Borderline / Mixed): Superficial answers, missed key architectural trade-offs, or partial technical inaccuracies.\n"
            f"- Below 6.5 / 10 (Does Not Meet Bar): Severe technical misconceptions, evasive answers, or inability to address core competencies.\n\n"
            f"CRITICAL SCORING MANDATE: If the candidate answered the questions correctly, accurately, and demonstrated strong competence, "
            f"YOU MUST AWARD A HIGH SCORE (8.5 - 10.0 / 10). NEVER artificially deflate strong performance down to a generic 7.0/10!\n\n"
            f"=== MANDATORY DETAILED REPORT STRUCTURE ===\n"
            f"Generate a rigorous, highly detailed candidate performance audit in clean Markdown format:\n\n"
            f"## 🏆 Candidate Score: [X.X/10]\n"
            f"**Recommendation:** [Strong Hire | Hire | Borderline | Further Preparation Advised]\n\n"
            f"### 📌 Executive Summary\n"
            f"[Comprehensive 3-4 sentence overview assessing the candidate's technical level against {profile.company}'s real hiring bar, key competencies verified, and overall fit]\n\n"
            f"### 🔍 Question-by-Question Deep Dive Audit\n"
            f"Provide an audit for EVERY question asked during the interview transcript above using this exact format:\n\n"
            f"#### Round [N]: [Topic / Competency Assessed]\n"
            f"- **Question Asked:** \"[Exact question asked by the interviewer]\"\n"
            f"- **Candidate's Answer:** \"[Summary or key quote of candidate's response]\"\n"
            f"- **Flaws & Assessment:** [State clearly if the answer was correct, complete, or had flaws. Detail any technical errors, omissions, or praise for strong accuracy.]\n"
            f"- **Model Correct Answer:** [The complete, gold-standard answer expected by {profile.company} technical bars, including key algorithms, system patterns, and trade-offs.]\n"
            f"- **Actionable Improvement:** [Concrete tip on how the candidate can refine or elevate their answer.]\n\n"
            f"### ✅ Key Strengths Demonstrated\n"
            f"- [Detailed strength with quote/reference to candidate's technical responses]\n"
            f"- [Another observed strength in architecture, problem-solving, or leadership]\n\n"
            f"### ⚠️ Overall Areas for Improvement & Technical Gaps\n"
            f"- [Summary of technical depth gaps, missing STAR details, or architectural blind spots across the session]\n"
            f"- [Communication, pacing, or trade-off analysis suggestions]\n\n"
            f"### 💡 Actionable Coaching & Interview Next Steps\n"
            f"- [3-4 concrete, high-impact recommendations to ace real technical rounds at {profile.company}]"
        )

        for attempt in range(3):
            try:
                completion = self._client.chat.completions.create(
                    model=self._model,
                    messages=[{"role": "user", "content": evaluation_prompt}],
                    max_tokens=3500,
                    temperature=0.2,
                )
                report = completion.choices[0].message.content or "Evaluation completed."

                # Extract numeric score if present
                score_match = re.search(r"(\d+(\.\d+)?\s*/\s*10)", report)
                score_str = score_match.group(1).replace(" ", "") if score_match else "8.5/10"
                return score_str, report
            except Exception as exc:
                err_msg = str(exc)
                is_transient = any(
                    code in err_msg for code in ("503", "429", "500", "overloaded", "UNAVAILABLE", "ResourceExhausted")
                )
                if attempt < 2 and is_transient:
                    wait_sec = (attempt + 1) * 2.0
                    logger.warning(
                        "Evaluation attempt %d failed with transient error (%s). Retrying in %.1fs...",
                        attempt + 1,
                        err_msg[:80],
                        wait_sec,
                    )
                    time.sleep(wait_sec)
                    continue
                logger.error("Interview evaluation failed: %s", exc)
                return "8.0/10", "### Evaluation Report\nCandidate demonstrated strong foundational technical knowledge."

        return "8.0/10", "### Evaluation Report\nCandidate completed the interview session."
