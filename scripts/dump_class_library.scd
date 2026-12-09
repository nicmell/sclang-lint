// dump_class_library.scd
//
// Dumps the SuperCollider class library to a JSON file for sclang-lint.
// Usage:
//
//     sclang scripts/dump_class_library.scd
//
// Output goes to sclang-lint/classlib.json in Platform.userConfigDir by default;
// override with the SCLANG_LINT_CLASSLIB environment variable.
//
// NOTE: top-level statements only — do NOT wrap in `( ... )`, sclang would
// not auto-execute the file.

var outPath, file, escapeStr, escapeName, classCount;

"sclang-lint dump: starting".postln;

outPath = "SCLANG_LINT_CLASSLIB".getenv ?? {
    Platform.userConfigDir +/+ "sclang-lint" +/+ "classlib.json"
};
File.mkdir(outPath.dirname);

escapeStr = { |s|
    var out = String.new;
    out = out ++ "\"";
    s.do { |c|
        case
            { c == $\\ } { out = out ++ "\\\\" }
            { c == $\" } { out = out ++ "\\\"" }
            { c == $\n } { out = out ++ "\\n" }
            { c == $\r } { out = out ++ "\\r" }
            { c == $\t } { out = out ++ "\\t" }
            { c.ascii < 32 } { out = out ++ "\\u00" ++ c.ascii.asHexString(2) }
            { out = out ++ c };
    };
    out ++ "\"";
};

escapeName = { |sym| escapeStr.value(sym.asString) };

file = File(outPath, "w");
file.write("{\"version\":1,\"classes\":[");

classCount = 0;
Class.allClasses.do { |cls, i|
    if(i > 0) { file.write(",") };
    file.write("{");
    file.write("\"name\":" ++ escapeName.value(cls.name));
    file.write(",\"parent\":");
    if(cls.superclass.notNil) {
        file.write(escapeName.value(cls.superclass.name));
    } {
        file.write("null");
    };

    file.write(",\"instVars\":[");
    (cls.instVarNames ? []).do { |n, j|
        if(j > 0) { file.write(",") };
        file.write(escapeName.value(n));
    };
    file.write("]");

    file.write(",\"classVars\":[");
    (cls.classVarNames ? []).do { |n, j|
        if(j > 0) { file.write(",") };
        file.write(escapeName.value(n));
    };
    file.write("]");

    file.write(",\"instMethods\":[");
    (cls.methods ? []).do { |m, j|
        if(j > 0) { file.write(",") };
        file.write("{\"name\":" ++ escapeName.value(m.name));
        file.write(",\"varArgs\":" ++ (m.varArgs == true).asString);
        file.write(",\"primitive\":" ++ (m.primitiveName.notNil and: { m.primitiveName != '' }).asString);
        file.write(",\"argTypes\":[");
        (m.prototypeFrame ? []).do { |v, k|
            var tag;
            if(v.isNil) { tag = "any" } {
            if(v.isNumber) { tag = "number" } {
            if(v.isKindOf(Symbol)) { tag = "symbol" } {
            if(v.isKindOf(String)) { tag = "string" } {
            if(v === true or: { v === false }) { tag = "bool" } {
            if(v.isKindOf(SequenceableCollection)) { tag = "collection" } {
                tag = "other"
            }}}}}};
            if(k > 0) { file.write(",") };
            file.write(escapeName.value(tag));
        };
        file.write("]");
        file.write(",\"argNames\":[");
        (m.argNames ? []).do { |an, k|
            if(k > 0) { file.write(",") };
            file.write(escapeName.value(an));
        };
        file.write("]}");
    };
    file.write("]");

    file.write(",\"classMethods\":[");
    (cls.class.methods ? []).do { |m, j|
        if(j > 0) { file.write(",") };
        file.write("{\"name\":" ++ escapeName.value(m.name));
        file.write(",\"varArgs\":" ++ (m.varArgs == true).asString);
        file.write(",\"primitive\":" ++ (m.primitiveName.notNil and: { m.primitiveName != '' }).asString);
        file.write(",\"argTypes\":[");
        (m.prototypeFrame ? []).do { |v, k|
            var tag;
            if(v.isNil) { tag = "any" } {
            if(v.isNumber) { tag = "number" } {
            if(v.isKindOf(Symbol)) { tag = "symbol" } {
            if(v.isKindOf(String)) { tag = "string" } {
            if(v === true or: { v === false }) { tag = "bool" } {
            if(v.isKindOf(SequenceableCollection)) { tag = "collection" } {
                tag = "other"
            }}}}}};
            if(k > 0) { file.write(",") };
            file.write(escapeName.value(tag));
        };
        file.write("]");
        file.write(",\"argNames\":[");
        (m.argNames ? []).do { |an, k|
            if(k > 0) { file.write(",") };
            file.write(escapeName.value(an));
        };
        file.write("]}");
    };
    file.write("]");

    file.write("}");
    classCount = classCount + 1;
};

file.write("]}");
file.close;

("Wrote " ++ classCount ++ " classes to " ++ outPath).postln;

0.exit;
