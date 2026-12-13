using System.Reflection;
using System.Reflection.Metadata;
using System.Reflection.Metadata.Ecma335;
using System.Text;
using ICSharpCode.Decompiler;
using ICSharpCode.Decompiler.CSharp;
using ICSharpCode.Decompiler.CSharp.OutputVisitor;
using ICSharpCode.Decompiler.Disassembler;
using ICSharpCode.Decompiler.Metadata;

namespace Atlas.Artifacts;

/// <summary>Do not probe the application directory, the GAC, package caches or network.</summary>
internal sealed class ModuleOnlyResolver : IAssemblyResolver, IDisposable
{
    public MetadataFile? Resolve(IAssemblyReference reference) => null;
    public MetadataFile? ResolveModule(MetadataFile mainModule, string moduleName) => null;
    public Task<MetadataFile?> ResolveAsync(IAssemblyReference reference) => Task.FromResult<MetadataFile?>(null);
    public Task<MetadataFile?> ResolveModuleAsync(MetadataFile mainModule, string moduleName) => Task.FromResult<MetadataFile?>(null);
    public IDisposable BeginSnapshot() => this;
    public void Dispose() { }
}

internal static class MethodViews
{
    /// <summary>Keep metadata, calls, IL and C# independent on partial or malformed input.</summary>
    internal static void Read(PEFile image, MethodDefinitionHandle method,
        Dictionary<string, object> metadata, Dictionary<string, string> texts, List<string> diagnostics)
    {
        var definition = image.Metadata.GetMethodDefinition(method);
        if (definition.RelativeVirtualAddress == 0 ||
            (definition.ImplAttributes & MethodImplAttributes.CodeTypeMask) != MethodImplAttributes.IL)
        {
            diagnostics.Add("method-no-il-body");
            return;
        }
        if (image.Metadata.AssemblyReferences.Count > 0) diagnostics.Add("external-references-unresolved");
        try
        {
            var body = image.GetMethodBody(definition.RelativeVirtualAddress);
            var reader = body.GetILReader();
            metadata["ilSize"] = reader.Length;
            if (reader.Length > 256 * 1024)
            {
                diagnostics.Add("method-too-large");
                return;
            }
            metadata["calls"] = Calls(reader, diagnostics);
        }
        catch (Exception) { diagnostics.Add("calls-incomplete"); }
        var resolver = new ModuleOnlyResolver();
        try
        {
            using var writer = LimitedWriter();
            using var output = new PlainTextOutput(writer);
            var disassembler = new ReflectionDisassembler(output, CancellationToken.None)
            {
                AssemblyResolver = resolver, ShowMetadataTokens = true, ShowRawRVAOffsetAndBytes = true
            };
            disassembler.DisassembleMethod(image, method);
            texts["il"] = writer.ToString();
        }
        catch (Exception) { diagnostics.Add("il-unavailable"); }
        try
        {
            var settings = new DecompilerSettings { ThrowOnAssemblyResolveErrors = false, UseDebugSymbols = false };
            var decompiler = new CSharpDecompiler(image, resolver, settings);
            var tree = decompiler.Decompile(method);
            using var writer = LimitedWriter();
            var tokens = TokenWriter.CreateWriterThatSetsLocationsInAST(writer, "    ");
            tree.AcceptVisitor(new CSharpOutputVisitor(tokens, settings.CSharpFormattingOptions));
            texts["csharp"] = writer.ToString();
            metadata["decompiledPoints"] = Positions(decompiler.CreateSequencePoints(tree), method, diagnostics);
        }
        catch (Exception) { diagnostics.Add(texts.ContainsKey("csharp") ? "csharp-points-unavailable" : "csharp-unavailable"); }
    }

    private static StringWriter LimitedWriter() => new(new StringBuilder(1024, 524288));

    /// <summary>Only report encoded operands. A virtual call's actual runtime target is unknown.</summary>
    private static List<object> Calls(BlobReader reader, List<string> diagnostics)
    {
        var calls = new List<object>();
        while (reader.RemainingBytes > 0)
        {
            int offset = reader.Offset;
            var opcode = ILParser.DecodeOpCode(ref reader);
            if (opcode is ILOpCode.Call or ILOpCode.Callvirt or ILOpCode.Newobj or ILOpCode.Calli)
            {
                if (calls.Count == 4096) { diagnostics.Add("calls-truncated"); break; }
                int token = reader.ReadInt32();
                calls.Add(new { offset, token, opcode = opcode.ToString().ToLowerInvariant() });
            }
            else ILParser.SkipOperand(ref reader, opcode);
            if (reader.Offset <= offset) throw new BadImageFormatException();
        }
        return calls;
    }

    /// <summary>Generated C# spans belong to this rendering, never to the user's source file.</summary>
    private static List<object> Positions(
        Dictionary<ICSharpCode.Decompiler.IL.ILFunction, List<ICSharpCode.Decompiler.DebugInfo.SequencePoint>> functions,
        MethodDefinitionHandle method, List<string> diagnostics)
    {
        var points = new List<object>();
        foreach (var (function, spans) in functions)
        {
            if (function.Warnings.Count > 0) diagnostics.Add("decompiler-warnings");
            if (function.Method?.MetadataToken != (EntityHandle)method || function.IsAsync || function.IsIterator) continue;
            foreach (var point in spans)
            {
                if (point.IsHidden) continue;
                if (points.Count == 4096) { diagnostics.Add("csharp-points-truncated"); return points; }
                points.Add(new {
                    offset = point.Offset, endOffset = point.EndOffset,
                    line = point.StartLine, column = point.StartColumn,
                    endLine = point.EndLine, endColumn = point.EndColumn
                });
            }
        }
        return points;
    }
}
