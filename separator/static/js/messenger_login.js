// Copy button of the messenger sign-in code and the 6-digit field (templates/account/messenger_login.html).
(function () {
  const code = document.getElementById("messenger-login-code");
  const copy = document.getElementById("messenger-login-copy");
  if (!code || !copy) return;
  const label = copy.textContent;
  const done = () => {
    copy.textContent = copy.dataset.copiedText;
    setTimeout(() => { copy.textContent = label; }, 2000);
  };
  code.addEventListener("focus", () => code.select());
  copy.addEventListener("click", () => {
    code.select();
    if (navigator.clipboard) {
      navigator.clipboard.writeText(code.value).then(done, () => document.execCommand("copy") && done());
    } else if (document.execCommand("copy")) {
      done();
    }
  });
})();

// The 6-digit field keeps digits only: a pasted "123 456" or "Код: 123456" becomes "123456" despite maxlength.
(function () {
  const otp = document.getElementById("messenger-login-otp");
  if (!otp) return;
  otp.addEventListener("paste", (event) => {
    const text = (event.clipboardData || window.clipboardData).getData("text");
    event.preventDefault();
    otp.value = text.replace(/\D/g, "").slice(0, 6);
  });
  otp.addEventListener("input", () => {
    const digits = otp.value.replace(/\D/g, "").slice(0, 6);
    if (digits !== otp.value) otp.value = digits;
  });
})();
