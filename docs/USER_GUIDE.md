# User Guide: Running SIGNET Agent

This guide takes you from a fresh download to a finished SIGNET network on UCI HPC3, using the
official example data. The app runs on your computer; all SIGNET steps run on HPC3 under your own account.

The window has four sections in the left rail: **Analysis**, **Data**, **Run history** and **Settings**.
The chat assistant sits beside them.

## 1. What you need

- macOS (the tested platform; Linux should work, Windows is not supported)
- [Python](https://www.python.org/downloads/) 3.11 or later
- [Node.js](https://nodejs.org/) 22.12 or later
- An HPC3 account with Duo. Off campus, connect to the UCI VPN first.
- One chat model: a [Gemini API key](https://aistudio.google.com/app/apikey), or a signed-in
  [Codex CLI](https://learn.chatgpt.com/docs/codex/cli) for local testing

## 2. Install and start

From the project folder:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
npm ci --prefix electron
npm start --prefix electron
```

The desktop window opens and starts the local Python service automatically. Next time, only
`npm start --prefix electron` is needed. After pulling a new version, close the window completely and
start it again so the Python service reloads.

**Chat model.** Open **Settings → Chat model** and enter your Gemini key (it is verified and stored in
the system keychain). For Codex, run `codex login` once in a terminal before starting the app.
Data, analysis and run history work without a chat model.

## 3. Connect to HPC3

1. Open **Settings → Remote compute** and start the HPC3 connection.
2. Sign in with your UCInetID and password, then approve the Duo prompt.
3. The first time, the app shows HPC3's host-key fingerprint. Confirm it before trusting.

## 4. Prepare the environment (once per account)

Still in **Settings → Remote compute**, **Environment readiness** checks six items: remote connection,
workspace directory, job scheduler, container runtime, SIGNET source code and SIGNET container.

- **Remote environment settings** shows and changes the workspace folder and the Slurm partition.
  `free` costs no allocation but its jobs can be preempted; `standard` charges your account.
- **Install SIGNET** installs the audited SIGNET commit with its example data.
- **Download container** downloads `signet-0.0.6.sif` (about 6 GB) as a Slurm job.
- **Check environment** checks again. Continue when every item is *Ready*.

**Reference data.** Stage 1 needs an imputation reference and a genetic map, Stage 2 a gene annotation
(GTF), and Stage 3 a clinical table. By default each dataset uses the files in the workspace folder's
`refdata/` (see [REFERENCE_DATA.md](REFERENCE_DATA.md) for what they are and where they come from).
This version of the app has no button to download them; an account that has never had them needs them
copied into `refdata/` first, or chosen per dataset under **Data → Reference files**.

## 5. Choose the input files (Data)

1. Open **Data** and select **Add dataset**. Give it a name.
2. In **Genotype data**, select **Choose remote files** and pick one PED file and its matching MAP file.
3. In **Gene expression data**, pick the expression matrix (gene IDs in the first column, one column per sample).
4. In **Clinical data**, pick a tab-separated table with participant ID, race and gender columns.
5. **Reference files** keeps the environment defaults unless you choose others.
6. In each section, select its validate button (**Validate genotype files**, **Validate expression file**,
   **Validate clinical file**). It reads the files without changing them and reports format problems and
   how many patients the files share. It does not convert anything; conversion happens inside Stage 1.

For the official example, the files are in the workspace folder on HPC3:

| Section | File |
|---|---|
| Genotype data | `software/<SIGNET commit>/example/geno/example.ped` and `example.map` |
| Gene expression data | `software/<SIGNET commit>/example/gexp/example_gexp` |
| Clinical data | `refdata/clinical.tsv` |

Custom data currently means TCGA-format data for one autosome, with a reference and genetic map that
cover that chromosome.

## 6. Run the analysis (Analysis)

Open **Analysis**, select the dataset, and open each stage in turn. Every stage has its own form:
review the settings and resources, then select **Submit**. Nothing runs on HPC3 until you submit,
and the chat assistant cannot submit for you. Each stage of the same run uses the previous stages' results.

| # | Stage | SIGNET | What you decide |
|---|---|---|---|
| 1 | Genotype QC and imputation | `-g` | QC thresholds. The job first freezes the inputs and converts the references to IMPUTE2 format |
| 2 | Expression preparation | `-t` | Review settings |
| 3 | Sample matching and adjustment | `-a` | Select **Check clinical file**, then choose how to treat race values SIGNET cannot handle (e.g. `Unknown`) and the number of principal components |
| 4 | Gene–variant associations (cis-eQTL) | `-c` | Significance threshold, distance and permutations |
| 5 | Network inference | `-n` | Bootstrap count and job size. This is the longest stage; `nboots` 10 is enough for a trial run |
| 6 | Visualization | `-v` | Frequency cutoff and number of subnetworks |

The panel on the right of each stage shows the scheduler state and measured progress. Jobs keep
running on HPC3 if you close the app; reopen it and the status is checked again.

**When a stage fails**, open **Execution logs and error details** to read the end of its output and
error logs, or ask the assistant why it failed. Select **Review a new attempt** to submit the same stage
again in the same run; earlier stages are kept.

**When a message says HPC3 timed out**, HPC3 (usually its `/pub` file system) answered too slowly.
Nothing was changed and a running job is not affected. Wait a moment and check again.

## 7. Results

After Stage 6, the stage shows:

- the gene regulatory network graph: select a gene to see its connections in the edge table
- the **SIGNET dashboard** card on the right, under the run details: **Open SIGNET dashboard** shows
  SIGNET's own dashboard in three tabs
  - **Network Summary**: genes with the most connections, and the connections already known in STRING
  - **Enrichment Analysis**: the interactive network, highlight genes from a `.txt` list, cluster by
    enrichment or modularity, and the pathway chart. When a figure was not produced, it says why
  - **Circular Plot**: the chromosome plot and the position of every connection
- **Download original results ZIP**: gene-level files only. Patient-level results of Stages 1–4 stay on HPC3.

**Run history** lists every run with its saved settings and attempts. To try other settings, open a
completed stage there and create a linked run; it reuses earlier results and keeps the original.

## 8. Using the chat assistant

The assistant answers in the language you write in. It follows what is selected on the left: open a
dataset and stage in **Analysis**, or a run in **Run history**, then ask, for example:

- "What does Stage 3 do and what input does it need?"
- "Is Stage 1 finished? How many samples remain?"
- "Why did Stage 4 fail?" It reads the scheduler record and the end of the log, with sample IDs and
  folder paths removed.
- "Which gene has the most connections? What regulates PGD?"

It can explain stages and settings, read status, counts and failure reasons, read gene-level network
results, and open the right stage form. It cannot submit, retry or cancel a job, and it never sees
patient-level data. Several questions in one message are answered one by one.

## 9. Troubleshooting

| Problem | What to do |
|---|---|
| Cannot connect to HPC3 | Check the VPN off campus and approve Duo within 3 minutes |
| "HPC3 timed out" or "took too long to respond" | HPC3 is slow; nothing was changed. Check again in a moment |
| A check "could not finish on HPC3" | The message shows HPC3's last error line. Check again; if it repeats, the input files or the workspace folder need attention |
| A stage failed | Read **Execution logs and error details** or ask the assistant, fix the cause, then **Review a new attempt** |
| A stage failed with no error in its log | Often a temporary HPC3 problem; **Review a new attempt** usually works |
| Chat does not answer | Check the Gemini key in **Settings → Chat model**, or run `codex login status` |
| `python3` or `npm` not found | Install Python 3.11+ / Node.js 22.12+ and open a new terminal |
