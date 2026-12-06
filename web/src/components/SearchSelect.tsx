import { useId, useMemo, useState } from "react";

export type SearchOption = { value: string; label: string; hint?: string };

/**
 * A text box that suggests matching names as you type, in a proper list (not the browser's grey datalist).
 * Typing a name that is not in the list keeps the typed text; `newHint` tells the user it will be added.
 */
export function SearchSelect({ value, options, onChange, placeholder, required, newHint, maxLength = 200, name, emptyText }: {
  value: string;
  options: SearchOption[];
  onChange: (text: string, option: SearchOption | null) => void;
  placeholder?: string;
  required?: boolean;
  /** Shown as the last line when the typed text matches nothing, e.g. "Added to Contacts as a new customer". */
  newHint?: string;
  maxLength?: number;
  name?: string;
  emptyText?: string;
}) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(-1);
  const query = value.trim().toLowerCase();
  const matches = useMemo(() => (query
    ? options.filter(option => option.label.toLowerCase().includes(query) || option.hint?.toLowerCase().includes(query))
    : options).slice(0, 50), [options, query]);
  const exact = options.some(option => option.label.toLowerCase() === query);
  const choose = (option: SearchOption) => { onChange(option.label, option); setOpen(false); setActive(-1); };
  return <div className="search-select" onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget)) setOpen(false); }}>
    <input role="combobox" aria-autocomplete="list" aria-expanded={open} aria-controls={`${id}-list`}
      aria-activedescendant={open && active >= 0 ? `${id}-${active}` : undefined} autoComplete="off" name={name}
      required={required} maxLength={maxLength} placeholder={placeholder ?? "Type to search or add"} value={value}
      onFocus={() => setOpen(true)} onClick={() => setOpen(true)}
      onChange={event => {
        const text = event.target.value;
        onChange(text, options.find(option => option.label.toLowerCase() === text.trim().toLowerCase()) ?? null);
        setOpen(true); setActive(-1);
      }}
      onKeyDown={event => {
        if (event.key === "Escape") { setOpen(false); return; }
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          event.preventDefault(); setOpen(true);
          if (matches.length) setActive(index => event.key === "ArrowDown" ? (index + 1) % matches.length : index <= 0 ? matches.length - 1 : index - 1);
        }
        if (event.key === "Enter" && open && active >= 0 && matches[active]) { event.preventDefault(); choose(matches[active]); }
      }} />
    {open ? <div className="search-select-list" id={`${id}-list`} role="listbox">
      {matches.map((option, index) => <button key={option.value} id={`${id}-${index}`} type="button" role="option" tabIndex={-1}
        aria-selected={index === active} className={index === active ? "active" : undefined}
        onMouseDown={event => event.preventDefault()} onClick={() => choose(option)}>
        <span>{option.label}</span>{option.hint ? <small>{option.hint}</small> : null}
      </button>)}
      {!matches.length && !query ? <p>{emptyText ?? "Nothing here yet. Type a name to add one."}</p> : null}
      {query && !exact && newHint ? <p className="search-select-new">“{value.trim()}” — {newHint}</p> : null}
    </div> : null}
  </div>;
}
