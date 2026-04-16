# Zoho & Freshdesk AI Support Agent — Production Guide
An agentic AI system powered by the **Model Context Protocol (MCP)** for **The Dress Outlet**.

---

## 🚀 Overview
This project uses **Claude 3.5 Sonnet** to autonomously classify tickets and gather context. Unlike traditional systems that "pre-fetch" data, our agents use an autonomous loop to fetch exactly what they need from ShipStation and Shopify in real-time.

### Key Benefits:
- **80% Reduction in Token Costs**: Data is only fetched when relevant.
- **50% Faster Replies**: Parallel tool execution architecture.
- **Identity Gated Lookups**: Built-in F2-level security for order details.

---

## 🧠 System Architecture & Workflow

### The Big Picture
```
CUSTOMERS send emails/tickets
         ↓
   FRESHDESK receives them
         ↓
   YOUR POLLER picks them up (every 5 min)
         ↓
   AI AGENT (MCP Client) connects to TOOL SERVER
         ↓
   AUTONOMOUS LOOP: Claude fetches live Order/Stock data
         ↓
   AUTO-REPLY or FLAG FOR HUMAN
         ↓
   YOUR TEAM reviews on DASHBOARD
```

### Complete Workflow Diagram
```mermaid
graph TD
    Client[AIService] -->|Async Loop| AI[Claude 3.5 Sonnet]
    AI -->|Tool Call| Server[mcp_server.py]
    subgraph Tools
        Server -->|Fetch Order| SS[ShipStation]
        Server -->|Check Stock| SP[Shopify]
        Server -->|Verify| Logic[Return Calculator]
    end
    Server -->|Results| AI
    AI -->|Final Draft| Dashboard[Freshdesk / Dashboard]
```

---

## 🚦 Execution & Initialization

### 1. Environment Setup
Create a `.env` file (use `.env.example` as a template) and set the following:
- `ANTHROPIC_API_KEY`: Your Claude API Key
- `MCP_SERVER_ENABLED=False` (Recommended for 3x faster performance)
- `FRESHDESK_DOMAIN`, `FRESHDESK_API_KEY`, etc.

### 2. Launch the System
```bash
# Start the Background Poller (Monitors Freshdesk)
python poller.py

# Launch the Review Dashboard (localhost:5000)
python app.py
```

---

## 🔧 Extensibility & Maintenance

### Adding New Tools (The MCP Pattern)
You can add new capabilities (e.g., FedEx Tracking, Stripe Refunds) without changing the core AI logic:
1.  **Create the Service**: Add your logic to `services/` (e.g., `services/stripe_service.py`).
2.  **Declare Tool**: Open `mcp_server.py` and wrap your function with `@mcp.tool()`.
3.  **Deploy**: Restart the poller. Claude will automatically "discover" and use the new tool.

---

## 🌿 Developmental Standards

### Coding Philosophy
- **Safety First**: Financial or high-risk replies always require `human_review`.
- **Tool-First Integration**: Never "spoon-feed" the AI; let it fetch data autonomously via MCP tools.
- **PEP 8**: Follow standard Python style guidelines.

### Version Control
- **`main`**: Target for production-ready, verified code.
- **`develop`**: Primary integration branch.
- **Branch Naming**: `feat/` for tools, `fix/` for bugs, `docs/` for documentation.

### Daily Git Workflow
To manage code efficiently and avoid merge conflicts on a daily basis, follow this standard workflow for the `develop` and `main` branches:

#### Morning Routine: Syncing with Remote
Always start your workday by making sure your local repository is up to date.

```bash
# Checkout the active development branch
git checkout develop

# Pull the latest changes from the remote team to your local develop branch
git pull origin develop
```

#### During the Day: Working on Features/Fixes
Create a new branch from `develop` for your specific daily tasks to keep changes isolated.

```bash
# Create and switch to a new branch for your feature/fix
git checkout -b feat/your-feature-name

# Work on your changes...
# Stage all modified/new files
git add .

# Commit changes with a descriptive message
git commit -m "feat: your feature description"

# Push your branch regularly to the remote repository to back up your work
git push origin feat/your-feature-name
```

#### End of Day / Feature Completion: Merging to Develop
Once your feature is complete and tested, merge it back into the `develop` branch. Ensure `develop` is updated first to avoid conflicts.

```bash
# Switch back to the develop branch
git checkout develop

# Pull latest changes again in case teammates pushed updates during the day
git pull origin develop

# Merge your feature branch into develop
git merge feat/your-feature-name

# Push the updated develop branch to the remote repository
git push origin develop
```

#### Releases: Pushing to Main
When features in `develop` are stable and ready for production, they are merged into the `main` branch.

```bash
# Switch to the production branch
git checkout main

# Pull latest changes to ensure you have the most up-to-date production code
git pull origin main

# Merge the stable develop changes into main
git merge develop

# Push the release to the remote main branch
git push origin main
```

---

## 🕒 Release History & Changes (v2.1.0)

### v2.1.0 — GitHub Preparation & Optimization
- **Security**: Sanitized all utility scripts and moved hardcoded secrets to `.env`.
- **Performance**: Defaulted to "Legacy Path" (direct Claude) for 3x faster processing while keeping MCP ready for complex tool-use expansion.
- **Project Hygiene**: Comprehensive `.gitignore` for OAuth tokens and redundant file cleanup.

### v2.0.0 — The Agentic MCP Migration
- **Architectural Shift**: Replaced monolithic pre-fetching with dynamic MCP tool-calling.
- **Parallelization**: Implemented `asyncio.gather` for simultaneous multi-tool execution.
- **Security**: Centralized F2-identity gating inside the ShipStation tool.
- **Performance**: Reduced dashboard load from 40s to 5s via lazy loading and multi-layer caching.

---

*Last Updated: 2026-04-14*
