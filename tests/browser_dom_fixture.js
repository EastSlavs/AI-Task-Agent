// Small simulated DOM; not a substitute for browser layout and action tests.
const assert = require("assert");
const {scripts,case:which} = JSON.parse(require("fs").readFileSync(0,"utf8"));
const compiled=Object.fromEntries(Object.entries(scripts).map(([k,v])=>[k,eval("("+v+")")]));
global.innerWidth=1280;
global.innerHeight=850;
global.NodeFilter={SHOW_TEXT:4};
let scroll=[0,0];
global.window={scrollY:0,scrollTo:(x,y)=>scroll=[x,y],scrollBy:(x,y)=>scroll=[x,y]};
global.getComputedStyle=el=>Object.assign({display:"block",visibility:"visible",opacity:"1",
    overflowX:"visible",overflowY:"visible"},el.style || {});
const rect = y=>({x:0,y,left:0,right:350,top:y,bottom:y+30,width:350,height:30});
class El {
    constructor(tag,attrs={},y=30,content="") {
        this.tagName=tag.toUpperCase();
        this.attrs=attrs;
        this.type=attrs.type || (tag==="input" ? "text" : tag==="button" ? "submit" : "");
        this.parentElement=null;this.children=[];this.isConnected=true;
        this.y=y;
        this.hidden=!!attrs.hidden;
        this.inert=false;
        this.text=content;
        this.isContentEditable=attrs.contenteditable==="true";
        this.ownerDocument=null;
        this.style={};
        this.scrollHeight=100;this.clientHeight=100;
    }
    add(child) {
        this.children.push(child);child.parentElement=this;child.ownerDocument=this.ownerDocument;
        return child;
    }
    getAttribute(name) {return this.attrs[name] ?? null;}
    hasAttribute(name) {return name in this.attrs;}
    getBoundingClientRect() {return rect(this.y);}
    getClientRects() {return this.hidden?[]:[rect(this.y)];}
    get textContent() {return this.text+this.children.map(c=>c.textContent).join("");}
    get innerText() {return this.textContent;}
    matches(selector) {
        const matchOne=part=>{
            const exclusions=[];
            part=part.trim().replace(/:not\(([^)]+)\)/g,(_,s)=>{exclusions.push(s);return "";});
            if(exclusions.some(s=>matchOne(s)))return false;
            const tag=part.match(/^[a-z0-9]+/i);
            if(tag && tag[0]!==this.tagName.toLowerCase())return false;
            for(const m of part.matchAll(/\[([^\]=]+)(?:=['"]?([^'"\]]+)['"]?)?\]/g)) {
                if(!this.hasAttribute(m[1]))return false;
                if(m[2]!==undefined && this.attrs[m[1]]!==m[2])return false;
            }
            return true;
        };
        return selector.split(",").some(matchOne);
    }
    querySelectorAll(selector) {
        return this.children.flatMap(c=>[...(c.matches(selector)?[c]:[]),...c.querySelectorAll(selector)]);
    }
    querySelector(selector) {return this.querySelectorAll(selector)[0] || null;}
    closest(selector) {
        for(let n=this;n;n=n.parentElement)if(n.matches(selector))return n;
        return null;
    }
}
const body=new El("body");
const doc={baseURI:"https://local.test/",URL:"https://local.test/",body,
    documentElement:{scrollHeight:3000},
    getElementById:id=>body.querySelectorAll("[id]").find(e=>e.attrs.id===id),
    createTreeWalker(root){
        const gather=e=>[...(e.text?[{parentElement:e,nodeValue:e.text}]:[]),...e.children.flatMap(gather)];
        const nodes=gather(root);let index=0;return {nextNode:()=>nodes[index++] || null};
    },
    createRange(){
        let node;
        return {selectNodeContents:n=>node=n,getClientRects:()=>node.parentElement.getClientRects()};
    }};
body.ownerDocument=doc;global.document=doc;
body.add(new El("p",{},100,"Visible paragraph"));
const ordinary=body.add(new El("input",{placeholder:"Normal search",type:"text"},120));
ordinary.value="INPUT_VALUE";
const password=body.add(new El("input",{placeholder:"password",type:"password"},165));
password.value="PASSWORD_VALUE";
const editable=body.add(new El("div",{contenteditable:"true",role:"textbox"},210,"EDITABLE_VALUE"));
const hidden=body.add(new El("p",{hidden:true},250,"HIDDEN_TEXT"));
body.add(new El("p",{},1500,"OFFSCREEN_TEXT"));
body.add(new El("p",{},1600,"long text ".repeat(100)));
const form=body.add(new El("form",{action:"/submit"},320));
const submit=form.add(new El("button",{type:"submit"},330,"Submit"));
submit.form=form;
const opts={scope:which==="visible"?"visible":"page",query:which==="query"?"OFFSCREEN_TEXT":"",
    offset:which==="next"?100:0,element_offset:0,max_elements:20,text_budget:100};
if(which==="meta") {
    compiled.PAGE_SCROLL_JS({direction:"down",pixels:900});
    console.log(JSON.stringify({normal:compiled.ELEMENT_META_JS(ordinary),
        password:compiled.ELEMENT_META_JS(password),submit:compiled.ELEMENT_META_JS(submit),scroll}));
} else {
    const result=compiled.PAGE_SNAPSHOT_JS(opts);
    // Do not serialize the element references (circular DOM).
    delete result.nodes;
    console.log(JSON.stringify(result));
}
