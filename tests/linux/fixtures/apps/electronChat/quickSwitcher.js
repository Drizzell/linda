// A chat program's channels with a quick switcher, as Discord's: Control+K opens a dialog whose combo
// box filters a list of channels, kept as its active descendant. Enter takes the dialog away at once,
// with the focus in it, so that the focus falls to the page; the channel chosen is shown in the next
// task, its new message box taking the focus; and once the dialog's exit transition is over, the focus
// is given back to what had it as the dialog opened, as Discord's focus-layers library does, which by
// then went with the old channel.
const CHANNELS = {
	general: ["Ala: Hello everyone", "Bartek: Good morning"],
	random: ["Celina: Anyone up for lunch"],
	music: ["Darek: New album out today"],
};
// Milliseconds the dialog takes to go, after which the focus is given back.
const EXIT_TRANSITION = 300;
const channelView = document.getElementById("channel");
const layers = document.getElementById("layers");

function showChannel(name) {
	const heading = document.createElement("h1");
	heading.textContent = name;
	const list = document.createElement("ol");
	list.setAttribute("aria-label", "Messages");
	for (const text of CHANNELS[name]) {
		const item = document.createElement("li");
		item.textContent = text;
		list.append(item);
	}
	// Each channel has a message box of its own: a rich text editor, as chat programs write in.
	const composer = document.createElement("div");
	composer.setAttribute("role", "textbox");
	composer.setAttribute("aria-multiline", "true");
	composer.setAttribute("aria-label", `Message #${name}`);
	composer.contentEditable = "true";
	composer.innerHTML = "<div><span><br></span></div>";
	const form = document.createElement("form");
	form.append(composer);
	channelView.replaceChildren(heading, list, form);
	document.title = `#${name} - Switcher fixture`;
	composer.focus();
}

function openSwitcher() {
	if (layers.firstChild) {
		return;
	}
	const returnTo = document.activeElement;
	const dialog = document.createElement("div");
	dialog.setAttribute("role", "dialog");
	dialog.setAttribute("aria-modal", "true");
	dialog.setAttribute("aria-label", "Quick switcher");
	const input = document.createElement("input");
	input.type = "text";
	input.autocomplete = "off";
	input.setAttribute("role", "combobox");
	input.setAttribute("aria-label", "Where would you like to go?");
	input.setAttribute("aria-expanded", "true");
	input.setAttribute("aria-controls", "results");
	input.setAttribute("aria-autocomplete", "list");
	const results = document.createElement("div");
	results.id = "results";
	results.setAttribute("role", "listbox");
	results.setAttribute("aria-label", "Results");
	dialog.append(input, results);
	layers.append(dialog);
	let chosen = 0;
	let names = [];

	function list() {
		names = Object.keys(CHANNELS).filter((name) => name.includes(input.value));
		chosen = Math.min(chosen, Math.max(names.length - 1, 0));
		results.replaceChildren(
			...names.map((name, index) => {
				const option = document.createElement("div");
				option.id = `result-${name}`;
				option.setAttribute("role", "option");
				option.setAttribute("aria-selected", String(index === chosen));
				option.textContent = name;
				return option;
			}),
		);
		if (names.length) {
			input.setAttribute("aria-activedescendant", `result-${names[chosen]}`);
		} else {
			input.removeAttribute("aria-activedescendant");
		}
	}

	function close() {
		dialog.remove();
		setTimeout(() => returnTo?.focus(), EXIT_TRANSITION);
	}

	input.addEventListener("input", () => {
		chosen = 0;
		list();
	});
	input.addEventListener("keydown", (event) => {
		if (event.key === "ArrowDown" || event.key === "ArrowUp") {
			event.preventDefault();
			chosen = (chosen + (event.key === "ArrowDown" ? 1 : names.length - 1)) % names.length;
			list();
		} else if (event.key === "Escape") {
			event.preventDefault();
			close();
		} else if (event.key === "Enter" && names.length) {
			event.preventDefault();
			const name = names[chosen];
			close();
			setTimeout(() => {
				history.pushState({}, "", `#${name}`);
				showChannel(name);
			}, 0);
		}
	});
	list();
	input.focus();
}

document.addEventListener("keydown", (event) => {
	if (event.ctrlKey && event.key === "k") {
		event.preventDefault();
		openSwitcher();
	}
});
showChannel("general");
