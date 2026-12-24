"""Stable GUI and CLI surface for the seven use-case modules."""

from goh_mm.application import (
    activation,
    catalogue,
    developer,
    diagnostics,
    launch_share,
    snapshots,
    vfs,
)
from goh_mm.application.session import FacadeError as FacadeError
from goh_mm.application.session import FacadeProfileError as FacadeProfileError
from goh_mm.application.session import FacadeSafetyError as FacadeSafetyError
from goh_mm.application.session import FacadeValidationError as FacadeValidationError
from goh_mm.application.session import StaleStateError as StaleStateError
from goh_mm.application.session import WorkbenchSession


class WorkbenchFacade(WorkbenchSession):
    """Bind typed use cases directly, preserving signatures and revision semantics."""

    refresh = catalogue.refresh
    update_settings = catalogue.update_settings
    check_for_updates = catalogue.check_for_updates
    update_window_geometry = catalogue.update_window_geometry
    poll_process_status = catalogue.poll_process_status
    set_draft_tokens = catalogue.set_draft_tokens
    set_draft_refs = catalogue.set_draft_refs
    select_profile = catalogue.select_profile
    discard_draft = catalogue.discard_draft
    add_mod = catalogue.add_mod
    remove_mod = catalogue.remove_mod
    move_mod = catalogue.move_mod
    reorder_draft = catalogue.reorder_draft
    reorder_draft_tokens = catalogue.reorder_draft_tokens
    plan_dependencies = catalogue.plan_dependencies
    activate_with_dependencies = catalogue.activate_with_dependencies
    sort_draft = catalogue.sort_draft
    validate_active = activation.validate_active
    apply_active = activation.apply_active
    update_patch = activation.update_patch
    validate_active_state = activation.validate_active_state
    create_snapshot = snapshots.create_snapshot
    list_snapshots = snapshots.list_snapshots
    preview_snapshot = snapshots.preview_snapshot
    export_snapshot = snapshots.export_snapshot
    restore_snapshot = snapshots.restore_snapshot
    list_presets = launch_share.list_presets
    create_preset = launch_share.create_preset
    save_current_preset = launch_share.save_current_preset
    delete_preset = launch_share.delete_preset
    rename_preset = launch_share.rename_preset
    export_preset_share_code = launch_share.export_preset_share_code
    import_preset_share_code = launch_share.import_preset_share_code
    import_share_to_draft = launch_share.import_share_to_draft
    load_share_result_to_draft = launch_share.load_share_result_to_draft
    load_preset_draft = launch_share.load_preset_draft
    apply_preset = launch_share.apply_preset
    rebuild_vfs = vfs.rebuild_vfs
    analyze_conflicts = vfs.analyze_conflicts
    read_diff = vfs.read_diff
    run_static_audit = vfs.run_static_audit
    scan_saves = snapshots.scan_saves
    apply_save_order = snapshots.apply_save_order
    apply_save_order_from_path = snapshots.apply_save_order_from_path
    diagnose_log = diagnostics.diagnose_log
    diagnose = diagnostics.diagnose
    export_diagnostic_report = diagnostics.export_diagnostic_report
    export_report = diagnostics.export_report
    clear_shader_cache = diagnostics.clear_shader_cache
    sync_pipeline = developer.sync_pipeline
    inspect_import = developer.inspect_import
    import_mod = developer.import_mod
    launch = launch_share.launch
    create_shortcut = launch_share.create_shortcut
