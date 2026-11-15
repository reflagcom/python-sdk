const form = document.querySelector("#evaluate-form");
const button = document.querySelector("#send");
const status = document.querySelector("#status");
const resultStatus = document.querySelector("#result-status");
const telemetryStatus = document.querySelector("#telemetry-status");
const result = document.querySelector("#result");

function showStatus(data) {
  status.textContent = `${data.mode.toUpperCase()} · SDK ${data.client_status} · version ${data.flag_state_version ?? "none"}`;
  status.dataset.mode = data.mode;
}

async function loadStatus() {
  try {
    const response = await fetch("/api/status", { cache: "no-store" });
    if (!response.ok) throw new Error(`Status request failed (${response.status})`);
    const data = await response.json();
    showStatus(data);
    const key = document.querySelector("#flag-key");
    const previousKey = key.value;
    const options = data.flags.map((flagKey) => {
      const option = document.createElement("option");
      option.value = flagKey;
      option.textContent = flagKey;
      return option;
    });
    key.replaceChildren(...options);
    if (data.flags.length) {
      key.value = data.flags.includes(previousKey) ? previousKey : data.flags[0];
    } else {
      const empty = document.createElement("option");
      empty.value = "";
      empty.textContent = "No remote flags loaded";
      key.replaceChildren(empty);
      resultStatus.textContent = data.client_status === "ready"
        ? "The remote definitions contain no flags."
        : "No valid remote definitions received. Inspect the server logs.";
    }
  } catch (error) {
    status.textContent = error.message;
  }
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  button.disabled = true;
  result.textContent = "{}";
  resultStatus.textContent = "Evaluating…";
  telemetryStatus.textContent = "Waiting for telemetry confirmation…";
  try {
    const context = JSON.parse(document.querySelector("#context").value);
    if (context === null || Array.isArray(context) || typeof context !== "object") {
      throw new Error("Context must be a JSON object.");
    }
    const payload = {
      flag_key: document.querySelector("#flag-key").value,
      context,
      default: JSON.parse(document.querySelector("#default").value),
      refresh: document.querySelector("#refresh").checked,
      telemetry: document.querySelector("#telemetry").checked,
    };
    const response = await fetch("/evaluate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json();
    result.textContent = JSON.stringify(data, null, 2);
    if (!response.ok) {
      resultStatus.textContent = `Request failed (${response.status}).`;
      telemetryStatus.textContent = "No telemetry confirmation for this request.";
    } else {
      const refreshFailed = payload.refresh && ![200, 304].includes(data.last_fetch?.status_code);
      resultStatus.textContent = refreshFailed
        ? "Refresh failed — showing the last accepted values. Inspect the server logs."
        : "Evaluation complete.";
      showStatus(data);
      const telemetry = data.telemetry;
      const messages = {
        acknowledged: `bulk acknowledged (${telemetry.events_attempted} events).`,
        failed: "telemetry delivery failed or was not acknowledged. Failed batches are not retried.",
        warning: "bulk acknowledged with server warnings; not all events may have been accepted.",
        deduplicated_or_empty: "no new telemetry sent (SDK deduplication or empty queue).",
        disabled: "telemetry disabled for this request.",
      };
      telemetryStatus.textContent = "Live: " + messages[telemetry.outcome];
    }
  } catch (error) {
    resultStatus.textContent = error.message;
    telemetryStatus.textContent = "No delivery confirmation received.";
  } finally {
    button.disabled = false;
  }
});

loadStatus();
