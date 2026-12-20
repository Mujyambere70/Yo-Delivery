"""Reproduce the local CSP-compatible OpenCV glue from @techstark/opencv-js 4.10.0-release.1.

Use the unmodified dist/opencv.js as input. Keep the WASM binary unchanged.
"""
import base64
import pathlib
import sys

source = pathlib.Path(sys.argv[1]).read_text()


def replace(start, end, text):
    global source
    a = source.index(start)
    b = source.index(end, a)
    source = source[:a] + text + source[b:]


replace('return new Function("body"', '}function extendError', '''
return Object.defineProperty(function(){"use strict";return body.apply(this, arguments)}, "name",{value:name});
''')
replace('return new Function("dynCall"', '}var fp;', '''
return function(...args) {return dynCall(rawFunction,...args)};
''')
replace('var argsList="";var argsListWired=', '}function heap32VectorToArray', '''
return function(...args) {
    if(args.length!==argCount-2) throwBindingError(humanName+": wrong argument count");
    const start=isClassMethodFunc?1:2;
    const stack=needsDestructorStack?[]:null, wired=[];
    try {
        for(let i=start;i<argCount;i++) wired.push(argTypes[i].toWireType(stack,i===1?this:args[i-2]));
        const result=cppInvokerFunc(cppTargetFunc,...wired);
        if(returns) return argTypes[0].fromWireType(result);
    } finally {
        if(stack) runDestructors(stack);
        else wired.forEach((v,i)=>{const drop=argTypes[start+i].destructorFunction;if(drop)drop(v);});
    }
};
''')
replace('var signatureName=retType.name', '}function __emval_g', '''
return __emval_addMethodCaller(function(handle,name,destructors,ptr) {
    const args=types.slice(1).map(type=>{
        const value=type.readValueFromPointer(ptr);
        ptr+=type.argPackAdvance;
        return value;
    });
    try {
        const result=handle[name](...args);
        if(!retType.isVoid)return retType.toWireType(destructors,result);
    } finally {
        args.forEach((arg,i)=>types[i+1].deleteObject?.(arg));
    }
});
''')
prefix = "data:application/octet-stream;base64,AG"
start = source.index(prefix)
end = source.index(chr(34), start)
blob = base64.b64decode(source[start:end].split(",")[1], validate=True)
pathlib.Path("static/vendor/vision/opencv.wasm").write_bytes(blob)
source = source[:start] + "opencv.wasm" + source[end:]
pathlib.Path("static/vendor/vision/opencv.js").write_text("// CSP build. See tools/opencv_csp.py\n" + source)
