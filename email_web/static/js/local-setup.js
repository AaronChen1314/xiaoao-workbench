function readSetupToken() {
  const storageKey = "xiaoao-local-setup";
  const fragment = location.hash.slice(1);
  if (/^[A-Za-z0-9_-]{43}$/.test(fragment)) {
    sessionStorage.setItem(storageKey, fragment);
    history.replaceState(null, "", location.pathname);
  }
  const token = sessionStorage.getItem(storageKey) || "";
  document.getElementById("setup-token").value = token;
  document.getElementById("setup-submit").disabled = !token;
  document.getElementById("setup-instructions").hidden = Boolean(token);
}

window.addEventListener("hashchange", readSetupToken);
readSetupToken();
