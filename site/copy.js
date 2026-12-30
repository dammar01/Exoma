// Copy buttons stay hidden without JavaScript or a clipboard; the command is plain text.
if (navigator.clipboard) {
  const status = document.querySelector("[role=status]");
  let statusTimer;
  for (const button of document.querySelectorAll("button[data-copied]")) {
    const command = button.previousElementSibling;
    const label = button.textContent;
    let timer;
    const say = (text) => {
      button.textContent = text;
      status.textContent = text;
      clearTimeout(timer);
      timer = setTimeout(() => {
        button.textContent = label;
        if (timer === statusTimer) status.textContent = "";
      }, 2500);
      statusTimer = timer;
    };
    button.hidden = false;
    button.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(command.textContent.trim());
        say(button.dataset.copied);
      } catch {
        getSelection().selectAllChildren(command);
        say(button.dataset.failed);
      }
    });
  }
}
