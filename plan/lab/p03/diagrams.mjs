import {JSDOM} from 'jsdom'
import {readFileSync} from 'node:fs'
const dom = new JSDOM('<!doctype html><body></body>')
globalThis.window = dom.window
globalThis.document = dom.window.document
const { default: mermaid } = await import('mermaid')
mermaid.initialize({startOnLoad:false, securityLevel:"strict"})
let diagrams=0
for(const f of process.argv.slice(2)){
  for(const entry of readFileSync(f,"utf8").matchAll(/^```mermaid\n([\s\S]*?)^```/gm)){
    const result=await mermaid.parse(entry[1])
    if (!result) throw new Error(f)
    console.log(f,result.diagramType)
    diagrams++
  }
}
if(!diagrams) throw new Error("no diagrams")
console.log("Mermaid OK",diagrams)
