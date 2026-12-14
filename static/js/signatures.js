(function () {
  const panel = document.querySelector("[data-signature-panel]");
  if (!panel) return;

  const endpointBase = panel.dataset.signatureEndpoint;

  function clearCanvas(canvas) {
    const context = canvas.getContext("2d");
    context.clearRect(0, 0, canvas.width, canvas.height);
  }

  panel.querySelectorAll("[data-signature-role]").forEach((card) => {
    const role = card.dataset.signatureRole;
    const canvas = card.querySelector(".signature-canvas");
    const nameInput = card.querySelector(".signature-name");
    const saveButton = card.querySelector(".save-signature");
    const clearButton = card.querySelector(".clear-signature-pad");
    const message = card.querySelector(".signature-save-message");
    if (!canvas || !saveButton) return;

    const context = canvas.getContext("2d");
    context.lineWidth = 3;
    context.lineCap = "round";
    context.lineJoin = "round";
    context.strokeStyle = "#17243b";
    let drawing = false;
    let hasInk = false;

    function point(event) {
      const rect = canvas.getBoundingClientRect();
      return {
        x: (event.clientX - rect.left) * (canvas.width / rect.width),
        y: (event.clientY - rect.top) * (canvas.height / rect.height)
      };
    }

    canvas.addEventListener("pointerdown", (event) => {
      event.preventDefault();
      drawing = true;
      canvas.setPointerCapture(event.pointerId);
      const position = point(event);
      context.beginPath();
      context.moveTo(position.x, position.y);
      context.lineTo(position.x + 0.1, position.y + 0.1);
      context.stroke();
      hasInk = true;
    });

    canvas.addEventListener("pointermove", (event) => {
      if (!drawing) return;
      const position = point(event);
      context.lineTo(position.x, position.y);
      context.stroke();
    });

    ["pointerup", "pointercancel", "lostpointercapture"].forEach((eventName) => {
      canvas.addEventListener(eventName, () => {
        drawing = false;
        context.beginPath();
      });
    });

    clearButton?.addEventListener("click", () => {
      clearCanvas(canvas);
      hasInk = false;
      if (message) message.textContent = "Signature pad cleared.";
    });

    saveButton.addEventListener("click", async () => {
      if (!nameInput.value.trim()) {
        if (message) message.textContent = "Enter the signer's name first.";
        nameInput.focus();
        return;
      }
      if (!hasInk) {
        if (message) message.textContent = "Draw the signature before saving.";
        return;
      }

      saveButton.disabled = true;
      if (message) message.textContent = "Saving signature…";
      try {
        const response = await fetch(endpointBase.replace("__role__", encodeURIComponent(role)), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ signer_name: nameInput.value.trim(), signature: canvas.toDataURL("image/png") })
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "Could not save signature.");

        const saved = result.signature;
        const savedSignature = card.querySelector(".saved-signature");
        if (savedSignature) {
          savedSignature.classList.remove("signature-empty");
          savedSignature.replaceChildren();
          const image = document.createElement("img");
          image.src = `data:image/png;base64,${saved.image}`;
          image.alt = `Saved ${card.querySelector("h3").textContent} e-signature`;
          savedSignature.appendChild(image);
          const meta = document.createElement("p");
          meta.className = "signature-meta mb-0";
          meta.textContent = `Signed by ${saved.signed_by || saved.signer_name} · ${new Date(saved.signed_at).toLocaleString()}`;
          savedSignature.appendChild(meta);
        }
        clearCanvas(canvas);
        hasInk = false;
        if (message) message.textContent = "Signature saved.";
      } catch (error) {
        if (message) message.textContent = error.message;
      } finally {
        saveButton.disabled = false;
      }
    });
  });
})();
