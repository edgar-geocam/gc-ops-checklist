"""Diagnostic — introspect bpmn-js v17 to find the right way to drill."""

import json


def test_introspect_drill_api(page, fresh_project, base_url):
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_function(
        "() => window.__modeler && document.querySelectorAll('.drilldown-arrow').length > 0",
        timeout=10_000,
    )
    info = page.evaluate("""
        () => {
            const m = window.__modeler;
            const reg = m.get('elementRegistry');
            const canvas = m.get('canvas');
            const allElements = reg.getAll();
            const subProcessIds = allElements.filter(e => {
                const bo = e.businessObject || {};
                return bo.$type === 'bpmn:SubProcess';
            }).map(e => ({
                id: e.id,
                type: e.type,
                isPlane: !!e.children && Array.isArray(e.children),
                hasParent: !!e.parent,
                parentId: e.parent && e.parent.id,
            }));
            const planeRoots = (typeof canvas.getRootElements === 'function')
                ? canvas.getRootElements().map(r => ({ id: r.id, type: r.type }))
                : 'no getRootElements';
            const currentRoot = canvas.getRootElement();
            // Try finding root for first stage
            const stageId = 'Stage_PrePlan';
            const findRootById = typeof canvas.findRoot === 'function' ? canvas.findRoot(stageId) : 'no findRoot';
            const stageEl = reg.get(stageId);
            const findRootByBO = (typeof canvas.findRoot === 'function' && stageEl) ? canvas.findRoot(stageEl.businessObject) : null;
            return {
                subProcessIds: subProcessIds.slice(0, 8),
                planeRoots,
                currentRoot: { id: currentRoot.id, type: currentRoot.type },
                findRootById_Stage_PrePlan: findRootById ? { id: findRootById.id, type: findRootById.type } : null,
                findRootByBO_Stage_PrePlan: findRootByBO ? { id: findRootByBO.id, type: findRootByBO.type } : null,
                hasFindRoot: typeof canvas.findRoot === 'function',
            };
        }
    """)
    print("\n=== modeler introspection ===")
    print(json.dumps(info, indent=2))
    # Try to actually drill
    drill_result = page.evaluate("""
        () => {
            const m = window.__modeler;
            const reg = m.get('elementRegistry');
            const canvas = m.get('canvas');
            const stageId = 'Stage_PrePlan';
            const stageEl = reg.get(stageId);
            const before = canvas.getRootElement();
            const target = (typeof canvas.findRoot === 'function')
                ? (canvas.findRoot(stageEl.businessObject) || canvas.findRoot(stageId))
                : reg.get(stageId + '_plane');
            const result = { beforeRoot: before.id, target: target && target.id };
            if (target) {
                canvas.setRootElement(target);
                const after = canvas.getRootElement();
                result.afterRoot = after.id;
                result.changed = before.id !== after.id;
            }
            return result;
        }
    """)
    print("\n=== drill attempt ===")
    print(json.dumps(drill_result, indent=2))
