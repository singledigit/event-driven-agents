# Content Prep Agent

An event-driven content preparation pipeline for long-form video production. Orchestrates five phases — research, outline, demo code, script draft, and script edit — through a Lambda Durable Function with human-in-the-loop review via Telegram.

## Architecture

```mermaid
sequenceDiagram
    participant U as User (Telegram)
    participant TB as Telegram Bot Lambda
    participant O as Orchestrator (Durable)
    participant A as Agent Lambda

    U->>TB: Send topic message
    TB->>O: Async invoke (Event)
    TB->>U: "Starting pipeline..."

    Note over O: classify_task_step
    Note over O: create_pipeline_run_step
    Note over O: send_telegram_step (confirmation)
    O->>U: Pipeline started

    loop For each phase (research → outline → demo_code → script_draft → script_edit)
        Note over O: wait_for_callback ({phase}/agent)
        O->>A: Async invoke (Event) + callback_id
        Note over O: 💤 Sleeping (zero compute)
        Note over A: Bedrock call + parse output
        A->>O: send_durable_execution_callback_success (result)
        Note over O: Resumes

        Note over O: wait_for_callback ({phase}/review)
        O->>U: Phase output + Approve/Iterate/Go Back buttons
        Note over O: 💤 Sleeping (zero compute)

        alt Approve
            U->>TB: Tap ✅ Approve
            TB->>O: callback_success ({action: approve})
            Note over O: send_telegram_step
            O->>U: "✅ Phase approved. Starting next..."
        else Iterate
            U->>TB: Tap 🔄 Iterate + send feedback
            TB->>O: callback_success ({action: iterate, feedback})
            O->>U: "🔄 Revising with your feedback..."
            Note over O: wait_for_callback ({phase}/agent-revision-N)
            O->>A: Async invoke + feedback + callback_id
            A->>O: callback_success (revised result)
            Note over O: Back to review loop
        else Go Back
            U->>TB: Tap ⬅️ Go Back
            TB->>O: callback_success ({action: go_back, target_phase})
            Note over O: Jump to target phase
        end
    end

    O->>U: "🎉 All phases complete!"
```

The orchestrator never blocks waiting for agents. Each agent is invoked asynchronously and calls back the durable execution when done. Human review gates also use `wait_for_callback` with a 30-day timeout. The orchestrator consumes zero compute while waiting.

## Pipeline Flow

For each phase (research → outline → demo_code → script_draft → script_edit):

1. Orchestrator enters `wait_for_callback` and fires the agent Lambda async with the callback ID
2. Agent Lambda runs its Bedrock call, parses the result
3. Agent Lambda calls `send_durable_execution_callback_success` with the output
4. Orchestrator resumes, enters another `wait_for_callback` for human review
5. Sends output to Telegram with Approve / Iterate / Go Back buttons
6. User taps a button → Telegram Bot calls `send_durable_execution_callback_success`
7. Orchestrator resumes:
   - **Approve**: stores output, notifies user, moves to next phase
   - **Iterate**: notifies user, re-invokes agent with feedback
   - **Go Back**: jumps to a previous phase

## Durable Execution Steps

The orchestrator names every durable operation for traceability:

| Step Name | Type | Description |
|---|---|---|
| `classify_task_step` | `@durable_step` | Classify user message via Haiku 4.5 |
| `create_pipeline_run_step` | `@durable_step` | Create run ID and initial state |
| `send_telegram_step` | `@durable_step` | All Telegram notifications |
| `{phase}/agent` | `wait_for_callback` | Async agent invocation |
| `{phase}/agent-revision-{n}` | `wait_for_callback` | Agent re-invocation after feedback |
| `{phase}/review` | `wait_for_callback` | Human review gate |
| `{phase}/review-{n}` | `wait_for_callback` | Review after nth revision |

## Prerequisites

- AWS CLI configured with a `demo` profile
- AWS SAM CLI (v1.153.1+)
- Python 3.14
- Bedrock cross-region inference profile access enabled for:
  - `us.anthropic.claude-haiku-4-5-20251001-v1:0` (task routing)
  - `us.anthropic.claude-sonnet-4-20250514-v1:0` (outline, script draft)
  - `us.anthropic.claude-sonnet-4-5-20250929-v1:0` (research, demo code, script edit)

## Setup

### 1. Create a Telegram Bot

1. Open Telegram and search for **@BotFather**
2. Send `/newbot` and follow the prompts to name your bot
3. BotFather will give you a token — save this

### 2. Store the Bot Token in Secrets Manager

```bash
aws secretsmanager create-secret \
  --name content-prep-agent/telegram-bot-token \
  --secret-string "YOUR_BOT_TOKEN" \
  --profile demo
```

### 3. Deploy the Stack

```bash
sam sync
```

### 4. Register the Telegram Webhook

```bash
WEBHOOK_URL=$(aws cloudformation describe-stacks \
  --stack-name content-prep-agent \
  --profile demo \
  --query 'Stacks[0].Outputs[?OutputKey==`WebhookUrl`].OutputValue' \
  --output text)

curl -X POST "https://api.telegram.org/bot${YOUR_BOT_TOKEN}/setWebhook" \
  -H "Content-Type: application/json" \
  -d "{\"url\": \"${WEBHOOK_URL}\"}"
```

## Usage

1. **Send a topic** to your Telegram bot
2. **Research phase** runs → you get results with Approve / Iterate / Go Back buttons
3. **Approve** to move forward, **Iterate** to provide feedback and revise, **Go Back** to redo a previous phase
4. Repeat through outline → demo code → script draft → script edit
5. After approving the final edit, the pipeline completes

You can also reply directly to any phase output message with feedback text.

## Project Structure

```
├── template.yaml                 # SAM template
├── samconfig.toml                # SAM config (profile=demo)
├── layers/strands/               # Shared strands-agents layer
├── src/
│   ├── orchestrator/             # Durable function orchestrator
│   │   ├── app.py                # Pipeline handler + durable steps
│   │   ├── task_router.py        # Topic classification (Haiku 4.5)
│   │   ├── phase_runner.py       # Async Lambda invocation
│   │   ├── telegram_notifier.py  # Send outputs + callback buttons
│   │   ├── models.py             # Shared data models
│   │   └── requirements.txt
│   ├── telegram-bot/             # Webhook handler
│   ├── research-agent/           # Lambda (Sonnet 4.5)
│   ├── outline-agent/            # Lambda (Sonnet 4)
│   ├── demo-code-agent/          # Lambda (Sonnet 4.5)
│   ├── script-draft-agent/       # Lambda (Sonnet 4)
│   └── script-edit-agent/        # Lambda (Sonnet 4.5)
```

## Configuration

The stack uses the `demo` AWS profile (configured in `samconfig.toml`).

The Telegram bot token is resolved at deploy time from Secrets Manager (`content-prep-agent/telegram-bot-token`).

## Troubleshooting

**Bot doesn't respond:** Check the webhook — `curl https://api.telegram.org/bot${TOKEN}/getWebhookInfo`

**Agent timeout:** Agents have a 15-minute Lambda timeout and 10-minute Bedrock read timeout. If an agent fails, the orchestrator's `wait_for_callback` times out after 1 hour and reports failure to Telegram.

**Bedrock access denied:** Enable model access in the Bedrock console for us-west-2.

**Durable function issues:** The orchestrator uses `AutoPublishAlias: live`. Durable functions require qualified ARNs — the template handles this automatically.
