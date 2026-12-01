const loginPassword = document.getElementById("login-password");
const passwordToggle = document.querySelector(".login-password-toggle");

passwordToggle.addEventListener("click", () => {
  const reveal = loginPassword.type === "password";
  loginPassword.type = reveal ? "text" : "password";
  passwordToggle.setAttribute("aria-label", reveal ? "Hide password" : "Show password");
});
passwordToggle.hidden = false;
