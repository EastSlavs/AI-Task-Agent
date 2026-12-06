"""Fixed internal DOM readers. The model cannot supply or modify JavaScript."""
# These scripts intentionally never read cookies, storage, document HTML,
# input values, hidden form data, network traffic or embedded frame contents.
_HELPERS = r"""
const ws = s => String(s || "").replace(/\s+/g, " ").trim();
const cut = (s, n) => ws(s).slice(0,n);
const attr = (el, name) => el.getAttribute(name) || "";
const tag = el => String(el.tagName || "").toLowerCase();
const parent = el => el.parentElement || (el.getRootNode && el.getRootNode().host) || null;
function shown(el) {
    if (!el || !el.isConnected) return false;
    for (let p=el, i=0; p && i<80; p=parent(p),i++) {
        if (p.hidden || p.inert || attr(p,"aria-hidden")==="true") return false;
        const s=getComputedStyle(p);
        if (s.display==="none" || s.visibility==="hidden" ||
            s.visibility==="collapse" || Number(s.opacity)===0) return false;
    }
    return true;
}
function rectVisible(el, r, viewport) {
    if (!r || r.width<=0 || r.height<=0) return false;
    if (!viewport) return true;
    let l=Math.max(0,r.left), t=Math.max(0,r.top),
        rr=Math.min(innerWidth,r.right), b=Math.min(innerHeight,r.bottom);
    for (let p=parent(el), i=0; p && i<40 && rr>l && b>t; p=parent(p),i++) {
        if (tag(p)==="html" || tag(p)==="body") continue;
        const style=getComputedStyle(p);
        const ux=style.overflowX, uy=style.overflowY;
        if (["auto","scroll","hidden","clip"].includes(ux) ||
            ["auto","scroll","hidden","clip"].includes(uy)) {
            const pr=p.getBoundingClientRect();
            if (["auto","scroll","hidden","clip"].includes(ux)) {
                l=Math.max(l,pr.left); rr=Math.min(rr,pr.right);
            }
            if (["auto","scroll","hidden","clip"].includes(uy)) {
                t=Math.max(t,pr.top); b=Math.min(b,pr.bottom);
            }
        }
    }
    return rr>l && b>t;
}
function rendered(el,viewport=false) {
    if (!shown(el)) return false;
    const rects=el.getClientRects();
    for (let i=0;i<rects.length;i++) if (rectVisible(el,rects[i],viewport)) return true;
    return false;
}
function visibleLabelText(node,n=140) {
    if (!node || !shown(node) || node.isContentEditable) return "";
    const walker=node.ownerDocument.createTreeWalker(node,NodeFilter.SHOW_TEXT);
    let text="", item, count=0;
    // Element labels may contain hidden spans or nested editors. Read only
    // rendered non-editor text, never fall back to a subtree's textContent.
    while ((item=walker.nextNode()) && ++count<=200 && text.length<n) {
        const el=item.parentElement;
        if (!el || el.isContentEditable || el.closest(NO_TEXT) || !shown(el)) continue;
        text+=cut(item.nodeValue,n-text.length)+" ";
    }
    return cut(text,n);
}
function declaredLabel(el) {
    let label=attr(el,"aria-label");
    if (!label && attr(el,"aria-labelledby")) {
        label=attr(el,"aria-labelledby").split(/\s+/).slice(0,8)
          .map(id=>el.ownerDocument.getElementById(id))
          .filter(node=>node)
          .map(node=>visibleLabelText(node,120)).join(" ");
    }
    if (!label && el.labels) {
        label=Array.from(el.labels).slice(0,4)
          .map(node=>visibleLabelText(node,120)).join(" ");
    }
    return cut(label || attr(el,"placeholder") || attr(el,"title") || attr(el,"alt"),140);
}
function editableControl(el) {
    const t=tag(el), ty=String(el.type || attr(el,"type")).toLowerCase();
    return t==="textarea" || el.isContentEditable ||
           (t==="input" && ["","text","search","email","url","tel","number","password"].includes(ty));
}
function sensitiveControl(el,label) {
    const ty=String(el.type || attr(el,"type")).toLowerCase();
    const autocomplete=attr(el,"autocomplete").toLowerCase();
    const about=[attr(el,"name"),attr(el,"id"),label,attr(el,"placeholder")].join(" ");
    return ["password","file","hidden"].includes(ty) ||
           /(?:current-password|new-password|one-time-code|cc-|webauthn)/i.test(autocomplete) ||
           /password|passwd|passphrase|(?:^|[^a-z])otp(?:[^a-z]|$)|verification[\s_-]*code|captcha|credit[\s_-]*card|cvv|cvc|api[\s_-]*key|access[\s_-]*token|密码|口令|验证码|银行卡|信用卡|密钥|私钥|支付密码|身份证/i.test(about);
}
function roleOf(el) {
    const explicit=attr(el,"role").trim().split(/\s+/)[0];
    if (explicit) return explicit;
    const t=tag(el), ty=String(el.type || attr(el,"type")).toLowerCase();
    if (t==="a") return "link";
    if (t==="button" || (t==="input" && ["button","submit","reset","image"].includes(ty))) return "button";
    if (t==="select") return "combobox";
    if (t==="input" && ["checkbox","radio","range"].includes(ty)) return ty;
    if (editableControl(el)) return "textbox";
    if (t==="main" || t==="article" || t==="section") return "region";
    return "element";
}
function metadata(el) {
    if (!el || !el.isConnected) return null;
    const t=tag(el), ty=String(el.type || attr(el,"type")).toLowerCase();
    const role=roleOf(el), editable=!!editableControl(el);
    const fieldLike=editable || ["textbox","searchbox"].includes(role) ||
                    ["input","textarea","select"].includes(t);
    const region=["region","dialog","listbox"].includes(role) || ["section","main","article"].includes(t);
    const declared=declaredLabel(el);
    const sensitive=!!sensitiveControl(el,declared);
    let label=declared;
    if (sensitive) label="敏感输入框（需手动处理）";
    else if (!label && t==="input" && ["button","submit","reset"].includes(ty)) {
        // The attribute is a caption for these non-editable control types.
        label=attr(el,"value");
    }
    else if (!label && fieldLike) label=attr(el,"name") || role;
    else if (!label && region) {
        const heading=el.querySelector("h1,h2,h3");
        label=heading ? visibleLabelText(heading,120) || "页面区域" : "页面区域";
    } else if (!label && !fieldLike && !sensitive && !el.querySelector("[contenteditable],textarea,[role=textbox]")) {
        label=visibleLabelText(el,140);
    }
    let options=[];
    let optionMore=false;
    if (t==="select" && !sensitive) {
        const all=Array.from(el.options || []);
        options=all.filter(o=>!o.hidden && !o.disabled).slice(0,16)
                   .map(o=>({label:cut(o.label || o.textContent,80),selected:!!o.selected}));
        optionMore=all.length>options.length;
    }
    let href="";
    if (t==="a" && attr(el,"href")) {
        try { href=new URL(attr(el,"href"),el.ownerDocument.baseURI).href; }
        catch (_) {}
    }
    const form=el.form || (el.closest && el.closest("form"));
    let form_action="";
    if (form) {
        try { form_action=new URL(attr(el,"formaction") || attr(form,"action") ||
                       el.ownerDocument.URL,el.ownerDocument.baseURI).href; }
        catch (_) {}
    }
    const submit=(t==="button" && !!form && ty!=="button" && ty!=="reset") ||
                 (t==="input" && ["submit","image"].includes(ty));
    const rect=el.getBoundingClientRect();
    const style=getComputedStyle(el);
    const disabled=!!el.disabled || attr(el,"aria-disabled")==="true";
    const readonly=!!el.readOnly || attr(el,"aria-readonly")==="true";
    const scrollable=el.scrollHeight>el.clientHeight+5 &&
                     ["auto","scroll","hidden"].includes(style.overflowY);
    return {
        tag:t, type:ty, role:role, label:cut(label || role,140),
        editable:editable, sensitive:sensitive, disabled:disabled, readonly:readonly,
        rendered:rendered(el,false), in_view:rendered(el,true),
        href:href.length<=2048 ? href : "", href_too_long:href.length>2048,
        form_action:form_action.length<=2048 ? form_action : "", form_action_too_long:form_action.length>2048,
        has_form:!!form, submit:!!submit,
        download:!!(el.hasAttribute && el.hasAttribute("download")),
        target:cut(attr(el,"target"),80), inline_action:!!attr(el,"onclick"),
        actionable:["a","button","input","textarea","select"].includes(t) || editable ||
            ["button","link","checkbox","radio","combobox","tab","menuitem","option","switch","textbox","searchbox"].includes(role),
        checked: (ty==="checkbox" || ty==="radio") ? !!el.checked :
                 (attr(el,"aria-checked")==="true" ? true : attr(el,"aria-checked")==="false" ? false : null),
        options:options, option_more:optionMore, multiple:!!el.multiple,
        scrollable:!!scrollable, x:Math.round(rect.x), y:Math.round(rect.y)
    };
}
const INTERACTIVE="a[href],button,input:not([type=hidden]),textarea,select,"+
    "[contenteditable]:not([contenteditable=false]),[role=button],[role=link],[role=checkbox],[role=radio],"+
    "[role=combobox],[role=tab],[role=menuitem],[role=option],[role=switch],"+
    "[role=textbox],[role=searchbox],[tabindex]:not([tabindex='-1']),"+
    "main,article,section[id],[role=region],[role=dialog],[role=listbox]";
const NO_TEXT="script,style,noscript,template,svg,canvas,input,textarea,select,option,"+
    "[contenteditable]:not([contenteditable=false]),[role=textbox],[role=searchbox],[hidden],[aria-hidden=true]";
"""

_COLLECT = "(root, opts) => {" + _HELPERS + r"""
    if (!root || !root.isConnected) return {items:[],nodes:[],text:"",
        next_offset:0,more_text:false,more_elements:false,scan_limited:false};
    const viewport=opts.scope==="visible";
    const keyword=String(opts.query || "").toLowerCase();
    let items=[],nodes=[],seen=0,controlScanned=0,moreElements=false,limited=false;
    // Both interactive controls and a few labelled content regions get
    // read-only IDs. The Python side associates only displayed IDs with handles.
    const candidates=root.querySelectorAll(INTERACTIVE);
    function include(el) {
        if (!rendered(el,viewport)) return;
        const meta=metadata(el);
        if (!meta || !meta.rendered || (viewport && !meta.in_view)) return;
        const hay=[meta.label,meta.role,meta.type,meta.href.split(/[?#]/)[0]].join(" ").toLowerCase();
        if (keyword && !hay.includes(keyword)) return;
        if (seen++ < opts.element_offset) return;
        if (items.length>=opts.max_elements) { moreElements=true; return; }
        items.push(meta);
        nodes.push(el);
    }
    if (root.matches && root.matches(INTERACTIVE)) include(root);
    for (const el of candidates) {
        if (++controlScanned>20000) { limited=true; break; }
        if (moreElements) break;
        include(el);
    }
    let result="",offset=0,moreText=false,textNodes=0;
    const walker=root.ownerDocument.createTreeWalker(root,NodeFilter.SHOW_TEXT);
    let node;
    while ((node=walker.nextNode())) {
        if (++textNodes>30000) { limited=true; break; }
        const el=node.parentElement;
        if (!el || el.isContentEditable || el.closest(NO_TEXT) || !shown(el)) continue;
        // No editable/control values, including descendants of a custom textbox.
        if (viewport) {
            const range=root.ownerDocument.createRange();
            range.selectNodeContents(node);
            const rects=range.getClientRects();
            let found=false;
            for (let i=0;i<rects.length;i++) {
                if (rectVisible(el,rects[i],true)) { found=true; break; }
            }
            if (!found) continue;
        } else if (!rendered(el,false)) continue;
        const s=ws(node.nodeValue);
        if (!s || (keyword && !s.toLowerCase().includes(keyword))) continue;
        const block=s+"\n";
        if (offset+block.length <= opts.offset) { offset+=block.length; continue; }
        const part=block.slice(Math.max(0,opts.offset-offset));
        offset+=block.length;
        const remaining=opts.text_budget-result.length;
        result+=part.slice(0,remaining);
        if (part.length>remaining || result.length>=opts.text_budget) {
            moreText=true; break;
        }
    }
    return {
        items:items, nodes:nodes, text:result,
        next_offset:opts.offset+result.length, more_text:moreText,
        more_elements:moreElements, scan_limited:limited,
        scroll_y:Math.round(window.scrollY || 0),
        viewport_height:Math.round(innerHeight || 0),
        document_height:Math.round(root.ownerDocument.documentElement.scrollHeight || 0)
    };
}"""

PAGE_SNAPSHOT_JS = "(opts) => (" + _COLLECT + ")(document.body, opts)"
ELEMENT_SNAPSHOT_JS = _COLLECT
ELEMENT_META_JS = "(el) => {" + _HELPERS + "return metadata(el);}"

# User/model can only select a direction and bounded distance; this is not a
# general evaluate tool. A nested scroll region uses its nearest scroll box.
_SCROLL = r"""
function move(target,arg) {
    const d=arg.direction, amount=arg.pixels;
    if (d==="top") target.scrollTo(0,0);
    else if (d==="bottom") target.scrollTo(0,2000000000);
    else target.scrollBy(0,d==="up"?-amount:amount);
}
"""
PAGE_SCROLL_JS = "(arg) => {" + _SCROLL + "move(window,arg);}"
ELEMENT_SCROLL_JS = "(el,arg) => {" + _SCROLL + r"""
    let box=el;
    while (box && box!==document.body && box!==document.documentElement) {
        const s=getComputedStyle(box);
        if (box.scrollHeight>box.clientHeight+5 && ["auto","scroll","hidden"].includes(s.overflowY)) break;
        box=box.parentElement;
    }
    move(!box || box===document.body || box===document.documentElement ? window : box,arg);
}"""
