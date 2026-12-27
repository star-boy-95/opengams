"use strict";

(function () {
  const TOKEN_HEADER = "X-OpenGAMS-Manage-Token";
  const CUSTOM_COUNTRY_VALUE = "__CUSTOM__";

  const state = {
    token: "",
    preflight: null,
    project: null,
    trust: null,
    runs: [],
    activeRunId: null,
    selectedRunId: null,
    checkedSam: null, // {path, name} of the workbook on the page once its check has passed
    samCheckId: 0,
    runDataId: 0,
    shownSam: null,
    pollTimer: null,
    pendingRunAfterConsent: false,
    lastFocusedBeforeModal: null,
  };

  function el(id) {
    return document.getElementById(id);
  }

  function createNode(tag, attrs, text) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v !== null && v !== undefined) {
          node.setAttribute(k, String(v));
        }
      }
    }
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function badgeClassFor(status) {
    const norm = String(status || "").toUpperCase();
    if (norm === "PASS" || norm === "OK" || norm === "COMPLETED" || norm === "TRUSTED") {
      return "pill pill-ok";
    }
    if (norm === "WARN" || norm === "WARNING" || norm === "RUNNING") {
      return "pill pill-warn";
    }
    if (norm === "FAIL" || norm === "FAILED" || norm === "ERROR") {
      return "pill pill-fail";
    }
    return "pill pill-neutral";
  }

  async function apiGet(path) {
    const resp = await fetch(path, {
      method: "GET",
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    });
    const data = await resp.json();
    return { status: resp.status, data };
  }

  async function apiPost(path, body) {
    const resp = await fetch(path, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        [TOKEN_HEADER]: state.token,
      },
      body: JSON.stringify(body),
    });
    const data = await resp.json();
    return { status: resp.status, data };
  }

  function readSessionToken() {
    const meta = document.querySelector('meta[name="opengams-manage-token"]');
    state.token = meta ? meta.getAttribute("content") || "" : "";
  }

  function showFormError(message) {
    const banner = el("formErrorBanner");
    if (!message) {
      banner.hidden = true;
      banner.textContent = "";
      return;
    }
    banner.textContent = message;
    banner.hidden = false;
  }

  function renderReadiness(preflight) {
    state.preflight = preflight;
    const section = el("readinessSection");
    const heading = el("readinessHeading");
    const list = el("readinessList");
    const ready = Boolean(preflight && preflight.ready);

    section.classList.remove("ready", "blocked");
    section.classList.add(ready ? "ready" : "blocked");
    heading.textContent = ready
      ? "System Ready — All prerequisites verified"
      : "Action Required — Fix the checks below before running";

    const items = [];
    const checks = (preflight && Array.isArray(preflight.checks)) ? preflight.checks : [];
    for (const check of checks) {
      const status = String(check.status || "ok").toLowerCase();
      const li = createNode("li", { class: "readiness-item " + status });
      const top = createNode("div", { class: "readiness-item-top" });
      top.appendChild(createNode("span", null, check.name || "check"));
      top.appendChild(createNode("span", { class: badgeClassFor(status) }, status.toUpperCase()));
      li.appendChild(top);
      if (check.summary) {
        li.appendChild(createNode("div", null, check.summary));
      }
      if (check.fix && status !== "ok") {
        li.appendChild(createNode("div", { class: "readiness-fix" }, "Fix: " + check.fix));
      }
      items.push(li);
    }
    list.replaceChildren(...items);
    updateRunButtonState();
  }

  function renderProject(project) {
    state.project = project;
    el("projectPathLabel").textContent = project.project_dir || "";
    el("pinnedCommitBadge").textContent = "Commit: " + (project.pinned_commit || "—");
    const shortHash = project.manifest_sha256 ? project.manifest_sha256.slice(0, 12) + "…" : "—";
    el("manifestHashChip").textContent = "SHA-256: " + shortHash;

    // Populate Country selector
    const select = el("countrySelect");
    const previous = select.value;
    const options = [];
    const countries = Array.isArray(project.countries) && project.countries.length > 0
      ? project.countries
      : [project.country || "GHA"];

    for (const code of countries) {
      options.push(createNode("option", { value: code }, code));
    }
    options.push(createNode("option", { value: CUSTOM_COUNTRY_VALUE }, "Custom Country / SAM Workbook…"));
    select.replaceChildren(...options);

    if (previous && (countries.includes(previous) || previous === CUSTOM_COUNTRY_VALUE)) {
      select.value = previous;
    } else {
      select.value = project.country || countries[0];
    }

    // Target year default
    const yearInput = el("toYearInput");
    if (project.end_year) {
      yearInput.value = String(project.end_year);
    }

    // Scenarios checkboxes
    const boxWrap = el("scenarioCheckboxes");
    const avail = Array.isArray(project.available_scenarios) && project.available_scenarios.length > 0
      ? project.available_scenarios
      : ["none", "numtest"];
    const selectedSet = new Set(Array.isArray(project.scenarios) ? project.scenarios : ["none", "numtest"]);
    const nodes = [];
    avail.forEach((sc, idx) => {
      const id = "scenario_opt_" + idx;
      const label = createNode("label", { class: "checkbox-option", for: id });
      const cb = createNode("input", {
        type: "checkbox",
        id,
        name: "scenarios",
        value: sc,
      });
      cb.checked = selectedSet.has(sc);
      label.appendChild(cb);
      label.appendChild(createNode("span", null, sc));
      nodes.push(label);
    });
    boxWrap.replaceChildren(...nodes);
    syncCustomSamVisibility();
  }

  function renderTrust(trust) {
    state.trust = trust;
    const badge = el("trustBadge");
    const trusted = Boolean(trust && trust.trusted);
    badge.className = trusted ? "pill pill-ok" : "pill pill-warn";
    badge.textContent = trusted ? "Pinned Model Trusted" : "Consent Required";

    el("modalRepoValue").textContent = (trust && trust.repo) || "worldbank/MANAGE-WB";
    el("modalCommitValue").textContent = (trust && trust.pinned_commit) || "—";
    el("modalHashValue").textContent = (trust && trust.manifest_sha256) || "—";

    const execWrap = el("modalExecDirectivesWrap");
    const execList = el("modalExecDirectivesList");
    const directives = (trust && Array.isArray(trust.exec_directives)) ? trust.exec_directives : [];
    if (directives.length > 0) {
      const items = directives.slice(0, 12).map((d) => createNode("li", null, d));
      if (directives.length > 12) {
        items.push(createNode("li", null, "…and " + (directives.length - 12) + " more directive(s)"));
      }
      execList.replaceChildren(...items);
      execWrap.hidden = false;
    } else {
      execList.replaceChildren();
      execWrap.hidden = true;
    }
    updateRunButtonState();
  }

  function updateRunButtonState() {
    const btn = el("runBtn");
    const hint = el("runBtnHint");
    const ready = Boolean(state.preflight && state.preflight.ready);
    const trusted = Boolean(state.trust && state.trust.trusted);
    const running = Boolean(state.activeRunId);

    if (running) {
      btn.disabled = true;
      hint.textContent = "A model run is currently in progress.";
      return;
    }
    if (!ready) {
      btn.disabled = true;
      hint.textContent = "Run is disabled until all readiness checks pass.";
      return;
    }
    btn.disabled = false;
    if (!trusted) {
      hint.textContent = "Ready. Clicking Run will ask you to confirm the pinned model hash first.";
    } else {
      hint.textContent = "Ready to run. Outputs are saved to a new immutable run folder.";
    }
  }

  function isCustomCountry() {
    return el("countrySelect").value === CUSTOM_COUNTRY_VALUE;
  }

  function chosenSamName() {
    const files = el("samFileInput").files;
    return files && files.length > 0 ? files[0].name : el("samPathInput").value.trim();
  }

  function syncCustomSamVisibility() {
    const isCustom = isCustomCountry();
    el("customSamPanel").hidden = !isCustom;
    el("customCountryCodeWrap").hidden = !isCustom;
    renderRunData();
  }

  // What is missing in the form, or "".
  function missingChoice() {
    if (isCustomCountry() && !el("customCountryInput").value.trim()) {
      return "Type the code of the country, for example KEN.";
    }
    if (!Number.isInteger(Number(el("toYearInput").value)) || !el("toYearInput").value) {
      return "The target year has to be a whole number, for example 2030.";
    }
    return document.querySelector('#scenarioCheckboxes input[type="checkbox"]:checked') ? "" : "Select at least one scenario to run.";
  }

  // Says which data the run will use. The answer comes from the check that also starts the run.
  async function renderRunData() {
    const text = el("runDataText");
    state.runDataId += 1;
    const checkId = state.runDataId;
    state.shownSam = null;
    if (isCustomCountry() && chosenSamName() && !state.checkedSam) {
      text.textContent = "Your workbook " + chosenSamName() + " is not checked yet. This happens before the run starts.";
      return;
    }
    if (missingChoice()) {
      text.textContent = missingChoice();
      return;
    }
    text.textContent = "Looking up the data for this run…";
    await new Promise((resolve) => setTimeout(resolve, 250)); // more typing may follow
    if (checkId !== state.runDataId) {
      return;
    }
    let data;
    try {
      ({ data } = await apiPost("/api/run/check", collectRunPayload()));
    } catch (e) {
      data = { ok: false, error: e.message };
    }
    if (checkId !== state.runDataId) {
      return;
    }
    if (data.ok) {
      state.shownSam = data.sam;
      text.textContent = ["This run will use: country " + data.country + ", " + data.sam + ".", ...data.notes].join(" ");
    } else {
      text.textContent = "This run cannot start. " + data.error;
    }
  }

  // A changed choice needs a new check; the last one of file and path counts.
  function samChoiceChanged(changedId, otherId) {
    state.checkedSam = null;
    state.samCheckId += 1;
    if (el(changedId).value) {
      el(otherId).value = "";
    }
    el("samValidationOutput").hidden = true;
    el("samStatusHint").textContent = chosenSamName() ? "Not checked yet." : "";
    renderRunData();
  }

  function openConsentModal(pendingRun) {
    state.pendingRunAfterConsent = Boolean(pendingRun);
    state.lastFocusedBeforeModal = document.activeElement;
    el("consentAckCheckbox").checked = false;
    el("grantConsentBtn").disabled = true;
    const err = el("consentErrorBanner");
    err.hidden = true;
    err.textContent = "";

    const backdrop = el("consentModalBackdrop");
    backdrop.hidden = false;
    el("consentModal").focus();
  }

  function closeConsentModal() {
    el("consentModalBackdrop").hidden = true;
    state.pendingRunAfterConsent = false;
    if (state.lastFocusedBeforeModal && typeof state.lastFocusedBeforeModal.focus === "function") {
      state.lastFocusedBeforeModal.focus();
    }
  }

  async function submitTrustConsent() {
    if (!state.trust) {
      return;
    }
    const err = el("consentErrorBanner");
    err.hidden = true;
    err.textContent = "";
    el("grantConsentBtn").disabled = true;

    try {
      const { status, data } = await apiPost("/api/trust/grant", {
        pinned_commit: state.trust.pinned_commit,
        manifest_sha256: state.trust.manifest_sha256,
        confirmed: true,
      });
      if (status !== 200 || !data.ok) {
        err.textContent = data.error || "Could not record execution consent.";
        err.hidden = false;
        el("grantConsentBtn").disabled = !el("consentAckCheckbox").checked;
        return;
      }
      renderTrust(data.trust);
      const shouldRun = state.pendingRunAfterConsent;
      closeConsentModal();
      if (shouldRun) {
        await submitRunForm();
      }
    } catch (e) {
      err.textContent = "Network error while granting consent: " + e.message;
      err.hidden = false;
      el("grantConsentBtn").disabled = !el("consentAckCheckbox").checked;
    }
  }

  function readFileAsBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const result = String(reader.result || "");
        const comma = result.indexOf(",");
        resolve(comma >= 0 ? result.slice(comma + 1) : result);
      };
      reader.onerror = () => reject(new Error("Could not read selected file"));
      reader.readAsDataURL(file);
    });
  }

  function renderSamValidation(validation) {
    const box = el("samValidationOutput");
    box.hidden = false;
    box.classList.remove("valid", "invalid");
    box.classList.add(validation.valid ? "valid" : "invalid");

    const children = [];
    const header = createNode("div", null);
    header.appendChild(
      createNode("span", { class: badgeClassFor(validation.valid ? "PASS" : "FAIL") }, validation.valid ? "VALID SAM" : "ISSUES FOUND")
    );
    header.appendChild(createNode("span", null, " " + (validation.summary || "")));
    children.push(header);

    const allIssues = []
      .concat(Array.isArray(validation.issues) ? validation.issues : [])
      .concat(Array.isArray(validation.warnings) ? validation.warnings : []);
    if (allIssues.length > 0) {
      const ul = createNode("ul", { class: "validation-issues" });
      for (const issue of allIssues) {
        const parts = [];
        if (issue.sheet) parts.push("[" + issue.sheet + "]");
        if (issue.location) parts.push(issue.location + ":");
        parts.push(issue.message || "");
        if (issue.suggestion) parts.push("Suggestion: " + issue.suggestion);
        ul.appendChild(createNode("li", null, parts.join(" ").trim()));
      }
      children.push(ul);
    }
    box.replaceChildren(...children);
  }

  // Returns whether the workbook on the page can be used.
  async function validateSamWorkbook() {
    const hint = el("samStatusHint");
    const fileInput = el("samFileInput");
    const pathInput = el("samPathInput");
    const name = chosenSamName();
    state.checkedSam = null;
    if (!name) {
      hint.textContent = "Select a .xlsx file or enter a project-relative SAM path first.";
      return false;
    }
    state.samCheckId += 1;
    const checkId = state.samCheckId;
    hint.textContent = "Validating SAM workbook…";

    let report;
    try {
      let payload;
      if (fileInput.files && fileInput.files.length > 0) {
        payload = { filename: name, content_base64: await readFileAsBase64(fileInput.files[0]) };
      } else {
        payload = { sam_path: pathInput.value.trim() };
      }
      const { status, data } = await apiPost("/api/sam/validate", payload);
      report = status === 200 && data.ok
        ? data.validation
        : { valid: false, summary: data.error || "SAM validation failed." };
    } catch (e) {
      report = { valid: false, summary: "Validation error: " + e.message };
    }
    if (checkId !== state.samCheckId) {
      return false; // another workbook was chosen in the meantime
    }
    if (report.valid) {
      state.checkedSam = { path: report.sam_path, name };
      const code = el("customCountryInput");
      if (!code.value.trim() && report.country_code) {
        code.value = report.country_code;
      }
      hint.textContent = name + " is checked and will be used for the run.";
    } else {
      hint.textContent = name + " cannot be used. See below.";
    }
    renderSamValidation(report);
    renderRunData();
    return Boolean(report.valid);
  }

  function collectRunPayload() {
    const custom = isCustomCountry();
    const country = custom ? el("customCountryInput").value.trim() : el("countrySelect").value;
    const samPath = custom && state.checkedSam ? state.checkedSam.path : null;

    const toYear = Number(el("toYearInput").value);
    const scenarios = [];
    document.querySelectorAll('#scenarioCheckboxes input[type="checkbox"]:checked').forEach((cb) => {
      scenarios.push(cb.value);
    });
    const samSensitivity = Boolean(el("samSensitivityInput").checked);

    const payload = {
      country,
      to_year: toYear,
      scenarios,
      sam_sensitivity: samSensitivity,
    };
    if (samPath) {
      payload.sam_path = samPath;
    }
    return payload;
  }

  async function submitRunForm() {
    showFormError("");
    const custom = isCustomCountry();
    if (custom && chosenSamName() && !state.checkedSam && !(await validateSamWorkbook())) {
      showFormError("The SAM workbook cannot be used, so no run was started. See the messages below its name.");
      return;
    }
    if (missingChoice()) {
      showFormError(missingChoice());
      return;
    }
    if (!state.preflight || !state.preflight.ready) {
      showFormError("System readiness checks must pass before starting a run.");
      return;
    }
    if (!state.trust || !state.trust.trusted) {
      openConsentModal(true);
      return;
    }

    if (!state.shownSam) {
      await renderRunData();
    }
    if (!state.shownSam) {
      showFormError(el("runDataText").textContent);
      return;
    }
    const payload = { ...collectRunPayload(), shown_sam: state.shownSam };

    try {
      const { status, data } = await apiPost("/api/run", payload);
      if (status === 403 && data.code === "CONSENT_REQUIRED") {
        if (data.trust) {
          renderTrust(data.trust);
        }
        openConsentModal(true);
        return;
      }
      if (status === 412 && data.preflight) {
        renderReadiness(data.preflight);
        showFormError(data.error || "Preflight checks failed.");
        return;
      }
      if (!data.ok) {
        showFormError(data.error || "Could not start run.");
        renderRunData();
        return;
      }
      state.activeRunId = data.run_id;
      updateRunButtonState();
      renderLiveRun(data.run);
      startPollingRun(data.run_id);
      await refreshPastRuns();
    } catch (e) {
      showFormError("Request failed: " + e.message);
    }
  }

  function renderLiveRun(run) {
    if (!run) {
      return;
    }
    const badge = el("liveRunStatusBadge");
    badge.className = badgeClassFor(run.badge || run.status);
    badge.textContent = String(run.status || "idle").toUpperCase();

    const stepNum = run.step_index ? " (" + run.step_index + "/" + run.total_steps + ")" : "";
    el("liveStepText").textContent = "Step: " + (run.step || "running") + stepNum;
    el("liveYearText").textContent = run.year ? "Year: " + run.year + " / " + run.to_year : "";
    el("liveElapsedText").textContent =
      run.elapsed_seconds !== undefined && run.elapsed_seconds !== null
        ? "Elapsed: " + run.elapsed_seconds + "s"
        : "";

    const pct = Math.max(0, Math.min(100, Number(run.progress_pct || 0)));
    const bar = el("liveProgressBar");
    bar.setAttribute("aria-valuenow", String(Math.round(pct)));
    el("liveProgressFill").style.width = pct + "%";

    const lines = Array.isArray(run.log_tail) ? run.log_tail : [];
    const logEl = el("liveLogTail");
    logEl.textContent = lines.length ? lines.join("\n") : "Waiting for output…";
    logEl.scrollTop = logEl.scrollHeight;
    el("liveSamText").textContent = run.sam ? "SAM: " + run.sam : "";
    const error = el("liveRunError");
    error.textContent = run.error || "";
    error.hidden = !run.error;
  }

  function stopPollingRun() {
    if (state.pollTimer !== null) {
      window.clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function startPollingRun(runId) {
    stopPollingRun();
    async function poll() {
      try {
        const { status, data } = await apiGet("/api/runs/" + encodeURIComponent(runId) + "/status");
        if (status === 200 && data.ok && data.run) {
          renderLiveRun(data.run);
          if (data.run.status === "running" || data.run.status === "queued") {
            state.pollTimer = window.setTimeout(poll, 800);
            return;
          }
          state.activeRunId = null;
          updateRunButtonState();
          await refreshPastRuns();
          await loadRunSummary(data.run.canonical_run_id || runId);
          return;
        }
      } catch (_err) {
        // Retry once after backoff
      }
      state.activeRunId = null;
      updateRunButtonState();
    }
    state.pollTimer = window.setTimeout(poll, 500);
  }

  function renderPastRuns(runs) {
    state.runs = Array.isArray(runs) ? runs : [];
    const container = el("pastRunsList");
    if (state.runs.length === 0) {
      container.replaceChildren(createNode("p", { class: "empty-state" }, "No past runs yet."));
      return;
    }

    const buttons = [];
    for (const run of state.runs) {
      const btn = createNode("button", {
        type: "button",
        class: "run-item-btn" + (state.selectedRunId === run.run_id ? " selected" : ""),
      });
      const top = createNode("div", { class: "run-item-top" });
      top.appendChild(createNode("span", null, (run.country || "—") + " → " + (run.to_year || "—")));
      top.appendChild(createNode("span", { class: badgeClassFor(run.badge || run.status) }, run.badge || run.status));
      btn.appendChild(top);
      btn.appendChild(createNode("div", { class: "run-item-sub" }, run.run_id));
      if (run.caveat_count > 0) {
        btn.appendChild(
          createNode(
            "div",
            { class: "helper-text" },
            run.caveat_count + (run.alert_count > 0 ? " caveat(s) / alert(s)" : " informational note(s)")
          )
        );
      }
      btn.addEventListener("click", () => {
        loadRunSummary(run.run_id);
      });
      buttons.push(btn);
    }
    container.replaceChildren(...buttons);
  }

  function renderRunSummary(summary) {
    state.selectedRunId = summary.run_id;
    renderPastRuns(state.runs);

    const badge = el("summaryBadge");
    badge.className = badgeClassFor(summary.badge || summary.status);
    badge.textContent = summary.badge || summary.status || "UNKNOWN";

    const body = el("runSummaryBody");
    const fragments = [];

    // Prominent Do Not Use / Caveats alerts first
    if (Array.isArray(summary.caveats) && summary.caveats.length > 0) {
      // Info-only is a note, not a warning: neutral banner, no role=alert.
      const urgent = summary.caveats.some((c) => c.severity !== "INFO");
      const alertBox = createNode("div", {
        class: urgent ? "alert-banner alert-caveat" : "alert-banner",
        role: urgent ? "alert" : null,
      });
      alertBox.appendChild(createNode("h3", null, "Do Not Use / Caveats"));
      const ul = createNode("ul");
      for (const cav of summary.caveats) {
        const li = createNode("li");
        if (cav.severity) {
          li.appendChild(
            createNode(
              "span",
              {
                class:
                  cav.severity === "DO NOT USE"
                    ? "pill pill-fail"
                    : cav.severity === "INFO"
                      ? "pill pill-neutral"
                      : "pill pill-warn",
              },
              cav.severity
            )
          );
          li.appendChild(createNode("span", null, " "));
        }
        const text = (cav.scope ? cav.scope + ": " : "") + (cav.message || "");
        li.appendChild(createNode("span", null, text));
        ul.appendChild(li);
      }
      alertBox.appendChild(ul);
      fragments.push(alertBox);
    }

    if (summary.error) {
      fragments.push(createNode("div", { class: "alert-banner alert-danger" }, "This run stopped: " + summary.error));
    }

    // Metadata tiles
    const metaGrid = createNode("div", { class: "summary-meta-grid" });
    const tiles = [
      ["Run ID", summary.run_id],
      ["Country", summary.country || "—"],
      ["SAM", summary.sam || "—"],
      ["Target Year", summary.to_year || "—"],
      ["Scenarios", Array.isArray(summary.scenarios) ? summary.scenarios.join(", ") : "—"],
    ];
    for (const [label, val] of tiles) {
      const tile = createNode("div", { class: "meta-tile" });
      tile.appendChild(createNode("div", { class: "meta-label" }, label));
      tile.appendChild(createNode("div", { class: "meta-value" }, val));
      metaGrid.appendChild(tile);
    }
    fragments.push(metaGrid);

    // Download links
    const artifacts = summary.artifacts || {};
    const dlBar = createNode("div", { class: "download-bar" });
    if (artifacts["results_summary.xlsx"]) {
      dlBar.appendChild(
        createNode(
          "a",
          {
            class: "btn-link btn-primary",
            href: artifacts["results_summary.xlsx"],
            download: "results_summary.xlsx",
          },
          "Download Excel (results_summary.xlsx)"
        )
      );
    }
    for (const [fname, url] of Object.entries(artifacts)) {
      if (fname === "results_summary.xlsx") continue;
      dlBar.appendChild(
        createNode("a", { class: "btn-link btn-secondary btn-sm", href: url, download: fname }, fname)
      );
    }
    if (dlBar.childNodes.length > 0) {
      fragments.push(dlBar);
    }

    // Automated Checks table
    fragments.push(createNode("h3", { class: "sub-heading" }, "Automatic Verification Checks"));
    const checks = Array.isArray(summary.checks) ? summary.checks : [];
    if (checks.length > 0) {
      const table = createNode("table", { class: "data-table" });
      const thead = createNode("thead");
      const hrow = createNode("tr");
      for (const col of ["Check", "Status", "Details"]) {
        hrow.appendChild(createNode("th", { scope: "col" }, col));
      }
      thead.appendChild(hrow);
      table.appendChild(thead);

      const tbody = createNode("tbody");
      for (const chk of checks) {
        const tr = createNode("tr");
        tr.appendChild(createNode("td", null, chk.name || "check"));
        const stCell = createNode("td");
        stCell.appendChild(createNode("span", { class: badgeClassFor(chk.status) }, chk.status));
        tr.appendChild(stCell);
        tr.appendChild(createNode("td", null, chk.summary || chk.detail || ""));
        tbody.appendChild(tr);
      }
      table.appendChild(tbody);
      fragments.push(table);
    } else {
      fragments.push(createNode("p", { class: "empty-state" }, "No structured check records in this run folder."));
    }

    if (summary.summary_md) {
      fragments.push(createNode("h3", { class: "sub-heading" }, "One-Page Summary"));
      fragments.push(createNode("pre", { class: "summary-md-pre" }, summary.summary_md));
    }

    body.replaceChildren(...fragments);
  }

  async function loadRunSummary(runId) {
    try {
      const { status, data } = await apiGet("/api/runs/" + encodeURIComponent(runId) + "/summary");
      if (status === 200 && data.ok && data.summary) {
        renderRunSummary(data.summary);
      }
    } catch (_err) {
      // ignore transient UI error
    }
  }

  async function refreshPastRuns() {
    try {
      const { status, data } = await apiGet("/api/runs");
      if (status === 200 && data.ok) {
        renderPastRuns(data.runs);
      }
    } catch (_err) {
      // ignore
    }
  }

  async function refreshPreflight() {
    try {
      const { status, data } = await apiGet("/api/preflight");
      if (status === 200 && data.ok) {
        renderReadiness(data.preflight);
      }
    } catch (_err) {
      // ignore
    }
  }

  async function init() {
    readSessionToken();

    el("runForm").addEventListener("input", () => {
      showFormError(""); // the message was about the old choice
      renderRunData();
    });
    el("countrySelect").addEventListener("change", syncCustomSamVisibility);
    el("samFileInput").addEventListener("change", () => samChoiceChanged("samFileInput", "samPathInput"));
    el("samPathInput").addEventListener("input", () => samChoiceChanged("samPathInput", "samFileInput"));
    el("recheckReadinessBtn").addEventListener("click", refreshPreflight);
    el("refreshRunsBtn").addEventListener("click", refreshPastRuns);
    el("validateSamBtn").addEventListener("click", validateSamWorkbook);
    el("openConsentBtn").addEventListener("click", () => openConsentModal(false));
    el("closeConsentBtn").addEventListener("click", closeConsentModal);
    el("cancelConsentBtn").addEventListener("click", closeConsentModal);
    el("grantConsentBtn").addEventListener("click", submitTrustConsent);
    el("consentAckCheckbox").addEventListener("change", (ev) => {
      el("grantConsentBtn").disabled = !ev.target.checked;
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && !el("consentModalBackdrop").hidden) {
        closeConsentModal();
      }
    });
    el("runForm").addEventListener("submit", (ev) => {
      ev.preventDefault();
      submitRunForm();
    });

    try {
      const { status, data } = await apiGet("/api/state");
      if (status === 200 && data.ok) {
        renderReadiness(data.preflight);
        renderProject(data.project);
        renderTrust(data.trust);
        renderPastRuns(data.runs);
        if (data.active_run) {
          state.activeRunId = data.active_run.run_id;
          updateRunButtonState();
          renderLiveRun(data.active_run);
          startPollingRun(data.active_run.run_id);
        } else if (data.runs && data.runs.length > 0) {
          await loadRunSummary(data.runs[0].run_id);
        }
      }
    } catch (e) {
      showFormError("Failed to load runner state: " + e.message);
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
