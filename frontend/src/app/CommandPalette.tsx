import { useId, useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { campaignCommand, CAMPAIGN_WORKSPACE_PATH, searchCommands, workspaceGroup, type CommandRegistryEntry } from "./commandRegistry.mjs";
import "./cmdk.css";

interface Props {
  available: readonly CommandRegistryEntry[];
  onSelect: (command: CommandRegistryEntry, destination?: string) => void;
  onClose: () => void;
}

export function CommandPalette({ available, onSelect, onClose }: Props) {
  const [query, setQuery] = useState("");
  const [index, setIndex] = useState(0);
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const activeOption = useRef<HTMLDivElement>(null);
  const titleId = useId();
  const listId = useId();
  const results = searchCommands(query, available);
  const activeIndex = Math.min(index, results.length - 1);
  const active = results[activeIndex];
  const isCampaign = (command: CommandRegistryEntry) => command.navId === "ops-center" && campaignCommand(query);
  const optionId = (mnemonic: string) => listId + "-" + mnemonic;

  useLayoutEffect(() => {
    const modal = dialog.current!;
    modal.showModal();
    input.current?.focus();
    return () => modal.close();
  }, []);

  useLayoutEffect(() => {
    activeOption.current?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [active]);

  function select(command: CommandRegistryEntry) {
    dialog.current?.close();
    onSelect(command, isCampaign(command) ? CAMPAIGN_WORKSPACE_PATH : undefined);
  }

  function handleKeys(event: KeyboardEvent<HTMLInputElement>) {
    if (event.nativeEvent.isComposing || event.keyCode === 229 || !results.length) return;
    switch (event.key) {
      case "ArrowDown": setIndex(Math.min(activeIndex + 1, results.length - 1)); break;
      case "ArrowUp": setIndex(Math.max(activeIndex - 1, 0)); break;
      case "Home": setIndex(0); break;
      case "End": setIndex(results.length - 1); break;
      case "Enter": select(active); break;
      default: return;
    }
    event.preventDefault();
  }

  return (
    <dialog ref={dialog} className="cmdk-box" aria-labelledby={titleId}
      onCancel={(event) => { event.preventDefault(); onClose(); }}
      onClick={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <div className="cmdk-head">
        <label id={titleId} htmlFor={titleId + "-query"}>Command Bar</label>
        <button type="button" className="icon-btn" onClick={onClose} aria-label="Close Command Bar">×</button>
        <input ref={input} id={titleId + "-query"} className="cmdk-input" role="combobox"
          aria-autocomplete="list" aria-expanded="true" aria-controls={listId}
          aria-activedescendant={active ? optionId(active.mnemonic) : undefined}
          placeholder="Tên trang, mã lệnh hoặc từ khóa" value={query}
          onChange={(event) => { setQuery(event.target.value); setIndex(0); }}
          onKeyDown={handleKeys} />
      </div>
      <div className="cmdk-results">
        <div id={listId} role="listbox" aria-labelledby={titleId} className="cmdk-list">
          {results.map((result, idx) => (
            <div key={result.mnemonic} id={optionId(result.mnemonic)} role="option"
              aria-selected={idx === activeIndex} ref={idx === activeIndex ? activeOption : undefined}
              className="cmdk-item" onMouseDown={(event) => event.preventDefault()}
              onClick={() => select(result)}>
              <kbd className="mnemonic">{result.mnemonic}</kbd>
              <span><strong>{isCampaign(result) ? "Chiến dịch Regular" : result.titleEn}</strong>
                <small lang="vi">{isCampaign(result) ? "Orchestrator · System Observer" : result.titleVi}</small></span>
              <span className="cmdk-group">{workspaceGroup(result.navId)}</span>
            </div>
          ))}
        </div>
        {!results.length && <p className="cmdk-empty" role="status">No matching screen.</p>}
      </div>
      <div className="cmdk-foot">↑ ↓ to move · Enter to open · Esc to close</div>
    </dialog>
  );
}
