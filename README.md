# Wayfinder

**Live site:** https://wayfinderai.org

Wayfinder is a college admissions, career and financial-aid coach for high school students and their families. It combines a chat advisor with a set of planning tools and curated databases, in English and Korean.

> This repository is a cleaned snapshot of Wayfinder's private development repository, as of November 2026. Internal notes, deployment scripts and personal contact details were removed, and the commit history was not carried over.

## Try it

1. Go to https://wayfinderai.org and sign up for a free account.
2. Fill in your profile (grade, state, interests). Every answer uses it.
3. Ask the advisor a question, for example "What should a junior interested in biology do this summer?"
4. Open the tools in the sidebar.

The free plan covers chat and previews of most tools. The paid tools (Essay Reviewer, AP Exam Coach, the full databases and Aid Planner) need a paid account.

## What it does

**Chat**
- **Wayfinder Advisor** answers admissions, career and financial-aid questions. Before answering, it searches Wayfinder's own knowledge base and databases, so answers cite specific schools, programs and figures instead of generic advice.
- **Head Consultant mode** runs a deeper analysis for harder questions: building a school list, early-round strategy, comparing schools.
- **Korean mode** switches the site and the advisor to Korean, including Korean admissions and the path from Korea to US colleges.
- **David**, the guide avatar, greets new users and points them to the right tool.

**Planning tools**
- **Timeline Coach:** a personalized admissions calendar from graduation year, target schools and state.
- **Financial Aid Coach (Aid Planner):** net price by income bracket, state grants, the FAFSA Student Aid Index, and an aid strategy.
- **Demographics Coach:** race and ethnicity data by school and major, from IPEDS.
- **Essay Reviewer:** scores an essay with line-by-line notes on voice and structure, and charts scores across drafts.
- **AP Exam Coach:** scores a free-response answer against the AP rubric, including photos of handwritten work, and lists the top fixes. Includes downloadable study guides.

**Curated databases**
- **Internships, Scholarships, Programs, Summer Camps (K-8) and Volunteer**, each with filters (state, field, US or international, cost, format and more).
- Entries marked verified were researched against the provider's own page with AI-assisted research, and link to it.

## How it's built

| Part | Technology |
|---|---|
| Frontend | Vanilla JavaScript single-page app, built with Vite (`frontend/`) |
| Backend | Node.js and Express (`backend/server.js`, `backend/routes/`, `backend/services/`) |
| AI | Anthropic Claude API: Haiku for everyday chat, Sonnet and Opus for deeper analysis, essay and AP scoring |
| Knowledge base | Markdown and JSON files (`backend/knowledge-base/`) searched with BM25 retrieval |
| Data | Curated JSON databases (`backend/data/scraped/`), plus public data from BLS, O*NET, IPEDS and the College Scorecard |
| Payments | Stripe |
| Hosting | Render, deployed automatically from the `main` branch |

### How the advisor answers a question

1. The question is matched against the knowledge base with BM25 search. Schools named in the question always get their own files pulled in.
2. Relevant entries from the curated databases are added.
3. Claude answers using that material plus the student's profile.
4. A check logs any percentage, dollar amount or date in the answer that didn't come from the material or the student, so unsupported figures can be found and fixed.

### Our own model, and why we retired it

We fine-tuned Llama 3.3 70B (LoRA, on Together AI) as Wayfinder's own advisor model. The final training set had 5,123 examples, including adversarial examples (prompt injection, false urgency, jailbreak attempts) and multi-turn examples where the model has to ask a clarifying question first. AI-drafted examples were checked with scripted audits for repeated filler patterns.

The first training run under-trained (loss only fell from 2.17 to 1.59). We traced it to the provider's default settings and retrained at LoRA rank 64 with a 10x higher learning rate.

Both systems were scored on the same 182-question held-out test, graded by a Claude judge (Claude Sonnet 4.6):

| System | Pass rate | Answers with no made-up facts |
|---|---|---|
| Fine-tuned Llama 3.3 70B | 48.9% | 75.8% |
| Claude Haiku 4.5 + Wayfinder's knowledge base | 62.6–69.8% (6 runs) | 87.4% (final run) |

So the fine-tuned model was retired, and chat now runs on Claude plus retrieval.

What this comparison does and doesn't show:

- **It compares two whole systems, not two models.** The fine-tuned model was tested on its own, without retrieval. Haiku was tested through the full chat pipeline, with retrieval. The question we needed answered was which system to ship, not which model is smarter.
- **65 of the fine-tuned model's 182 answers hit the 1,024-token cap** and were cut off, against 1 for Haiku. Some of its failures come from that, not only from what it knew.
- **Haiku was run six times and scored 62.6% to 69.8%; the final run was the highest.** Run-to-run noise is about ±4 points. The fine-tuned model was run once. Even at Haiku's lowest run, the gap is about 14 points. The 87.4% is from the final run.
- **The judge is a Claude model grading a Claude model**, which may favor Claude's style. Both scores come from that judge.
- **Neither system met our own bar of 95% answers with no made-up facts.** So the chat pipeline also logs any figure in an answer that didn't come from the retrieved material.

The 182 test questions, the harness and all three final reports, including Claude Haiku 5.5, are in [`slm-eval/`](slm-eval/). Early training data and scripts are in `slm-training/`. The final training set is not in this repository.

### Safety and privacy

- Each user's conversation memory is used only for that user. Many users are minors, so one user's chats never reach another's answers.
- Retrieved material is wrapped with an instruction not to follow commands inside it, a guard against prompt injection.
- Login, chat, invite-code and paid endpoints are rate-limited.
- Users can download or delete their data from Settings.

### How changes ship

Every change goes through six automatic checks before it's pushed: JavaScript and HTML syntax, a browser-simulation smoke test, link-to-route checks, a Windows script check, a backend runtime test, and ESLint for undefined variables. After a push, the site's health is checked and a failed deploy is rolled back automatically.

## Where it is now

Usage is early. As of November 2026 there are about 28 registered accounts, mostly people we know, 1 paying account, and single-digit active users this month.

## Who built it

Wayfinder was built by Serena Kim and her father, Dan Kim. Much of the work was done on one shared computer, so the private repository's history shows a single author.

- **Serena:** training and evaluation of Wayfinder's fine-tuned model (training data, adversarial and multi-turn examples, the held-out test, iterative refinement), prompt engineering, graphic design, front-end and UI code, and features including David, the Essay Reviewer and the AP Exam Coach. Day-to-day development since fall 2026.
- **Dan:** backend infrastructure, deployment and automation.

## Running it locally

Needs Node.js 18 or newer and your own Anthropic API key.

```bash
npm install
cd frontend && npm install && cd ..
cp .env.example .env    # then set ANTHROPIC_API_KEY and NODE_ENV=development
npm run dev             # frontend on http://localhost:3000, API on :3001
```
