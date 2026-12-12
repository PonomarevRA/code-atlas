using System;
using System.Collections.Generic;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

/// <summary>Collect a single syntax tree's declarations and call sites before scoped binding.</summary>
internal sealed class BulkSyntax
{
    private sealed record Node(string Id, string Name, string Label, string Kind, int Line, int Column,
        int EndLine, string Signature, string QualifiedName, int? ParameterCount);
    private sealed record Edge(string Source, string Target, string Relation, int Line);
    private sealed record Site(string Source, string Name, string? Receiver, int ArgumentCount,
        int Line, int Column, string? Target);
    private readonly Dictionary<SyntaxNode, Node> owners = new();
    private readonly Dictionary<int, string> methods = new();
    private readonly List<Edge> edges = new();
    private readonly List<(SyntaxNode syntax, Site site)> pending = new();
    internal SyntaxTree Tree { get; }
    internal int IndexInRequest { get; }
    internal int FactCount => owners.Count + pending.Count;

    /// <summary>Keep paths logical and link output to the original input position.</summary>
    internal BulkSyntax(int index, SyntaxTree tree)
    {
        IndexInRequest = index;
        Tree = tree;
    }

    /// <summary>Walk active syntax in lexical order. Broken files require independent fallback.</summary>
    internal void Index()
    {
        var root = Tree.GetRoot();
        if (root.ContainsDiagnostics)
        {
            foreach (var diagnostic in Tree.GetDiagnostics())
                if (diagnostic.Severity == DiagnosticSeverity.Error) throw new InvalidDataException("syntax-error");
        }
        foreach (var syntax in root.DescendantNodes())
        {
            if (FactCount >= 32768) throw new InvalidDataException("fact-budget");
            switch (syntax)
            {
                case RecordDeclarationSyntax record: Add(record, record.Identifier, "record"); break;
                case ClassDeclarationSyntax cls: Add(cls, cls.Identifier, "class"); break;
                case StructDeclarationSyntax value: Add(value, value.Identifier, "struct"); break;
                case InterfaceDeclarationSyntax contract: Add(contract, contract.Identifier, "interface"); break;
                case EnumDeclarationSyntax enumeration: Add(enumeration, enumeration.Identifier, "enum"); break;
                case DelegateDeclarationSyntax decl: Add(decl, decl.Identifier, "delegate", decl.ParameterList); break;
                case MethodDeclarationSyntax method: Add(method, method.Identifier, "method", method.ParameterList); break;
                case ConstructorDeclarationSyntax ctor: Add(ctor, ctor.Identifier, "constructor", ctor.ParameterList); break;
                case DestructorDeclarationSyntax dtor: Add(dtor, dtor.Identifier, "destructor", dtor.ParameterList); break;
                case LocalFunctionStatementSyntax local: Add(local, local.Identifier, "local_function", local.ParameterList); break;
                case OperatorDeclarationSyntax op: Add(op, op.OperatorToken, "operator", op.ParameterList); break;
                case ConversionOperatorDeclarationSyntax conversion:
                    Add(conversion, conversion.ImplicitOrExplicitKeyword, "operator", conversion.ParameterList);
                    break;
                case PropertyDeclarationSyntax property: Add(property, property.Identifier, "property"); break;
                case IndexerDeclarationSyntax member: Add(member, member.ThisKeyword, "indexer", member.ParameterList); break;
                case VariableDeclaratorSyntax field when field.Parent?.Parent is BaseFieldDeclarationSyntax parent:
                    Add(field, field.Identifier, parent is EventFieldDeclarationSyntax ? "event" : "field");
                    break;
                case EventDeclarationSyntax ev: Add(ev, ev.Identifier, "event"); break;
                case EnumMemberDeclarationSyntax entry: Add(entry, entry.Identifier, "enum_member"); break;
                case InvocationExpressionSyntax invocation: CaptureInvocation(invocation); break;
                case ObjectCreationExpressionSyntax creation when creation.Type is NameSyntax type:
                    Capture(creation, type switch
                    {
                        QualifiedNameSyntax qualified => qualified.Right.Identifier.ValueText,
                        AliasQualifiedNameSyntax alias => alias.Name.Identifier.ValueText,
                        SimpleNameSyntax simple => simple.Identifier.ValueText,
                        _ => type.GetLastToken().ValueText
                    }, null, creation.ArgumentList?.Arguments.Count ?? 0);
                    break;
            }
        }
        if (owners.Count == 0) throw new InvalidDataException("no-declarations");
    }

    /// <summary>Expose only explicitly declared callable token offsets for exact symbol matching.</summary>
    internal void RegisterTargets(Dictionary<(SyntaxTree, int), string> targets)
    {
        foreach (var entry in methods) targets.Add((Tree, entry.Key), entry.Value);
    }

    /// <summary>Find enclosing declarations without attributing deferred lambda bodies to their callers.</summary>
    private Node? Owner(SyntaxNode syntax, bool call = false)
    {
        for (var parent = syntax.Parent; parent != null; parent = parent.Parent)
        {
            if (owners.TryGetValue(parent, out var owner)) return owner;
            if (call && parent is AnonymousFunctionExpressionSyntax or AttributeSyntax) return null;
        }
        return null;
    }

    /// <summary>Build overload-aware signatures using only identifier and parameter type tokens.</summary>
    private static string Signature(SyntaxNode declaration, string name, BaseParameterListSyntax? arguments)
    {
        var parameters = declaration switch
        {
            TypeDeclarationSyntax type => type.TypeParameterList,
            DelegateDeclarationSyntax del => del.TypeParameterList,
            MethodDeclarationSyntax method => method.TypeParameterList,
            LocalFunctionStatementSyntax local => local.TypeParameterList,
            _ => null
        };
        var result = new StringBuilder(name);
        if (parameters != null)
        {
            result.Append('<');
            foreach (var parameter in parameters.Parameters)
            {
                if (result[^1] != '<') result.Append(',');
                result.Append(parameter.Identifier.ValueText);
            }
            result.Append('>');
        }
        if (arguments != null)
        {
            result.Append('(');
            foreach (var parameter in arguments.Parameters)
            {
                if (result[^1] != '(') result.Append(',');
                foreach (var modifier in parameter.Modifiers) result.Append(modifier.Text).Append(' ');
                if (parameter.Type != null)
                    foreach (var token in parameter.Type.DescendantTokens()) result.Append(token.Text);
            }
            result.Append(')');
        }
        if (result.Length > 2048) throw new InvalidDataException("signature-budget");
        return result.ToString();
    }

    /// <summary>Use physical UTF-16 coordinates even when #line remaps diagnostic paths.</summary>
    private void Add(SyntaxNode syntax, SyntaxToken token, string kind, BaseParameterListSyntax? arguments = null)
    {
        var owner = Owner(syntax);
        string name = token.ValueText;
        string signature = Signature(syntax, name, arguments);
        string qualified = name;
        if (owner != null) qualified = owner.QualifiedName + "." + name;
        else
        {
            foreach (var parent in syntax.Ancestors())
                if (parent is BaseNamespaceDeclarationSyntax scope)
                    qualified = scope.Name.WithoutTrivia().ToString() + "." + qualified;
        }
        if (name.Length > 512 || qualified.Length > 2048) throw new InvalidDataException("name-budget");
        var location = Tree.GetLineSpan(token.Span).StartLinePosition;
        int line = location.Line + 1;
        string key = $"{Tree.FilePath}\0{kind}\0{qualified}\0{signature}\0{token.SpanStart}";
        string id = "roslyn:" + Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(key)).AsSpan(0, 16)).ToLowerInvariant();
        bool callable = arguments != null && kind is not ("indexer" or "delegate");
        var node = new Node(id, name, callable ? "." + name + "()" : name, kind, line, location.Character + 1,
            Tree.GetLineSpan(syntax.Span).EndLinePosition.Line + 1, signature, qualified, arguments?.Parameters.Count);
        owners.Add(syntax, node);
        if (callable) methods.Add(token.SpanStart, id);
        if (owner != null) edges.Add(new Edge(owner.Id, id, "contains", line));
    }

    /// <summary>Accept identifier chains only. Arbitrary receiver expressions can include literal data.</summary>
    private static string? Receiver(ExpressionSyntax expression)
    {
        if (expression is IdentifierNameSyntax id) return id.Identifier.ValueText;
        if (expression is ThisExpressionSyntax) return "this";
        if (expression is BaseExpressionSyntax) return "base";
        if (expression is not MemberAccessExpressionSyntax || expression.Span.Length > 512) return null;
        var names = new Stack<string>();
        while (expression is MemberAccessExpressionSyntax member && member.IsKind(SyntaxKind.SimpleMemberAccessExpression))
        {
            names.Push(member.Name.Identifier.ValueText);
            expression = member.Expression;
        }
        if (expression is not IdentifierNameSyntax root) return null;
        names.Push(root.Identifier.ValueText);
        return string.Join(".", names);
    }

    /// <summary>Capture direct and member calls separately from the nameof language construct.</summary>
    private void CaptureInvocation(InvocationExpressionSyntax syntax)
    {
        switch (syntax.Expression)
        {
            case SimpleNameSyntax direct when direct.Identifier.Text != "nameof":
                Capture(syntax, direct.Identifier.ValueText, "", syntax.ArgumentList.Arguments.Count);
                break;
            case MemberAccessExpressionSyntax member:
                var receiver = Receiver(member.Expression);
                Capture(syntax, member.Name.Identifier.ValueText, receiver, syntax.ArgumentList.Arguments.Count);
                break;
            case MemberBindingExpressionSyntax conditional:
                Capture(syntax, conditional.Name.Identifier.ValueText, null, syntax.ArgumentList.Arguments.Count);
                break;
        }
    }

    /// <summary>Record unresolved call sites separately from proven source edges.</summary>
    private void Capture(SyntaxNode syntax, string name, string? receiver, int count)
    {
        var owner = Owner(syntax, call: true);
        if (owner == null || name.Length > 512 || receiver?.Length > 512) return;
        var start = Tree.GetLineSpan(syntax.Span).StartLinePosition;
        pending.Add((syntax, new Site(owner.Id, name, receiver, count, start.Line + 1, start.Character + 1, null)));
    }

    /// <summary>Only emit an edge for a unique source method selected by Roslyn without site errors.</summary>
    private static string? Bind(SemanticModel model, SyntaxNode syntax, Dictionary<(SyntaxTree, int), string> targets)
    {
        var info = model.GetSymbolInfo(syntax);
        if (info.CandidateReason != CandidateReason.None || info.Symbol is not IMethodSymbol selected) return null;
        var method = (selected.ReducedFrom ?? selected).OriginalDefinition;
        if (method.IsImplicitlyDeclared || method.Locations.Length != 1) return null;
        var target = method.Locations[0];
        if (target.SourceTree == null || !targets.TryGetValue((target.SourceTree, target.SourceSpan.Start), out string? id))
            return null;
        foreach (var diagnostic in model.GetDiagnostics(syntax.Span))
            if (diagnostic.Severity == DiagnosticSeverity.Error) return null;
        return id;
    }

    /// <summary>Keep syntax-only results available when semantic binding is disabled.</summary>
    internal object Describe(SemanticModel? model, Dictionary<(SyntaxTree, int), string> targets)
    {
        var calls = new List<Site>(pending.Count);
        foreach (var (syntax, site) in pending)
        {
            string? target = model == null ? null : Bind(model, syntax, targets);
            if (target != null) edges.Add(new Edge(site.Source, target, "calls", site.Line));
            calls.Add(site with { Target = target });
        }
        return new { path = Tree.FilePath, ok = true, reason = "", nodes = owners.Values, edges, calls };
    }
}
