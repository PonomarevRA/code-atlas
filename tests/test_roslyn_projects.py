"""Contracts for static project selection and invalidation without evaluating user code."""
import pytest

from atlas import roslyn_projects as planner


def write(root, name, content):
    """Create just the XML declaration. The input source inventory is supplied independently."""
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding='utf-8')
    return path


def test_target_specific_props_references_and_language_version(tmp_path):
    """Include a link only in its declared framework and carry literal defines through targets."""
    write(tmp_path, 'Directory.Build.props', """<Project><PropertyGroup>
      <TargetFrameworks>net8.0;net9.0</TargetFrameworks>
      <DefineConstants>BASE</DefineConstants><LangVersion>12.0</LangVersion>
    </PropertyGroup></Project>""")
    write(tmp_path, 'api/App.csproj', """<Project Sdk="Microsoft.NET.Sdk">
      <PropertyGroup Condition="'$(TargetFramework)' == 'net9.0'">
        <DefineConstants>$(DefineConstants);NEXT</DefineConstants><LangVersion>preview</LangVersion>
      </PropertyGroup>
      <ItemGroup>
        <ProjectReference Include="..\\lib\\Lib.csproj" Condition="'$(TargetFramework)' != 'net8.0'"/>
        <Compile Include="../shared/Trace.cs" Condition="'$(TargetFramework)' == 'net9.0'"/>
      </ItemGroup>
    </Project>""")
    write(tmp_path, 'lib/Lib.csproj', '<Project/>')
    write(tmp_path, 'api/Directory.Build.targets', """<Project><PropertyGroup>
       <DefineConstants>$(DefineConstants);LATE</DefineConstants>
    </PropertyGroup></Project>""")
    plan = planner.build_plan(tmp_path, ['api/Program.cs', 'shared/Trace.cs'])
    old, new = plan['api/Program.cs']
    assert [old['framework'], new['framework']] == ['net8.0', 'net9.0']
    assert [old['languageVersion'], new['languageVersion']] == ['12.0', 'preview']
    assert {'NET8_0', 'BASE', 'LATE'} <= set(old['defines'])
    assert 'NEXT' not in old['defines']
    assert {'NET9_0', 'NET8_0_OR_GREATER', 'NEXT', 'LATE'} <= set(new['defines'])
    assert old['references'] == [] and new['references'] == ['lib/Lib.csproj']
    assert plan['shared/Trace.cs'] == [new]
    assert new['fingerprint'] != old['fingerprint']


def test_nearest_project_removes_and_adjacent_explicit_ownership(tmp_path):
    """Avoid assigning each source to every test project in the same directory."""
    write(tmp_path, 'Root.csproj', '<Project/>')
    write(tmp_path, 'lib/Lib.csproj', """<Project>
       <ItemGroup><Compile Remove="Excluded.cs"/></ItemGroup>
    </Project>""")
    for n in range(50):
        write(tmp_path, f'tests/Test{n}.csproj',
              f'<Project><ItemGroup><Compile Include="Test{n}.cs"/></ItemGroup></Project>')
    plan = planner.build_plan(tmp_path, ['app/App.cs', 'lib/Nested/X.cs', 'lib/Excluded.cs',
                                         'tests/Test10.cs', 'tests/Unknown.cs'])
    assert plan['app/App.cs'][0]['project'] == 'Root.csproj'
    assert plan['lib/Nested/X.cs'][0]['project'] == 'lib/Lib.csproj'
    assert 'compile-excluded' in plan['lib/Excluded.cs'][0]['limitations']
    assert [item['project'] for item in plan['tests/Test10.cs']] == ['tests/Test10.csproj']
    assert 'project-ownership-ambiguous' in plan['tests/Unknown.cs'][0]['limitations']


def test_disable_defaults_and_msbuild_namespace(tmp_path):
    """Read legacy MSBuild XML and keep only declared source inclusions."""
    write(tmp_path, 'P.csproj', """<Project xmlns="http://schemas.microsoft.com/developer/msbuild/2003">
       <PropertyGroup><EnableDefaultCompileItems>false</EnableDefaultCompileItems></PropertyGroup>
       <ItemGroup><Compile Include="A.cs;B.cs" Exclude="B.cs"/></ItemGroup>
    </Project>""")
    plan = planner.build_plan(tmp_path, ['A.cs', 'B.cs', 'C.cs'])
    assert [plan[name][0]['project'] for name in plan] == ['P.csproj', '', '']


def test_transitive_project_config_changes_invalidate_only_dependents(tmp_path):
    """Hash parent props and transitive references, including a project with no local sources."""
    for name, dependency in [('client', 'middle'), ('middle', 'lib')]:
        write(tmp_path, f'{name}/P.csproj',
              f'<Project><ItemGroup><ProjectReference Include="../{dependency}/P.csproj"/></ItemGroup></Project>')
    write(tmp_path, 'lib/P.csproj', '<Project/>')
    write(tmp_path, 'independent/P.csproj', '<Project/>')
    paths = ['client/C.cs', 'lib/L.cs', 'independent/I.cs']
    before = planner.build_plan(tmp_path, paths)
    write(tmp_path, 'lib/Directory.Build.props',
          '<Project><PropertyGroup><DefineConstants>CHANGED</DefineConstants></PropertyGroup></Project>')
    after = planner.build_plan(tmp_path, paths)
    assert before[paths[0]][0]['transitiveReferences'] == ['lib/P.csproj', 'middle/P.csproj']
    assert before[paths[2]] == after[paths[2]]
    for path in paths[:2]:
        assert before[path][0]['fingerprint'] != after[path][0]['fingerprint']


def test_unsupported_conditions_and_cycles_are_explicit(tmp_path):
    """Never infer symbols from a configuration which would require running the build."""
    write(tmp_path, 'A.csproj', """<Project>
       <Import Project="some.targets"/>
       <PropertyGroup Condition="'$(Configuration)'=='Release'"><DefineConstants>RELEASE</DefineConstants></PropertyGroup>
       <ItemGroup>
           <ProjectReference Include="A.csproj"/>
           <ProjectReference Include="../Outside.csproj"/>
           <ProjectReference Include="Missing.csproj"/>
       </ItemGroup>
    </Project>""")
    context = planner.build_plan(tmp_path, ['A.cs'])['A.cs'][0]
    assert 'RELEASE' not in context['defines']
    assert '../Outside.csproj' not in context['references']
    assert {'msbuild-evaluation-required', 'condition-not-evaluated', 'item-outside-root',
            'project-reference-unavailable', 'project-reference-cycle'} <= set(context['limitations'])


@pytest.mark.parametrize('bad', ['<!DOCTYPE Project [<!ENTITY x "oops">]><Project/>', '<Broken>'])
def test_invalid_xml_is_reported_without_losing_source(tmp_path, bad):
    """Unusable project XML must not cause file loss or an XML entity expansion."""
    write(tmp_path, 'Bad.csproj', bad)
    assert 'build-file-unavailable' in planner.build_plan(tmp_path, ['ok.cs'])['ok.cs'][0]['limitations']


def test_symlinked_config_is_ignored(tmp_path):
    """A linked project outside the captured root cannot select defines or compiler settings."""
    root = tmp_path / 'repo'
    root.mkdir()
    external = write(tmp_path, 'Outside.csproj', '<Project><PropertyGroup><DefineConstants>LEAK</DefineConstants></PropertyGroup></Project>')
    try:
        (root / 'Link.csproj').symlink_to(external)
    except OSError:
        pytest.skip('Creating symbolic links is unavailable')
    context = planner.build_plan(root, ['A.cs'])['A.cs'][0]
    assert not context['project'] and 'LEAK' not in context['defines']


def test_invalid_source_paths_rejected(tmp_path):
    """A non-relative inventory entry must not make ancestor lookup escape or loop."""
    for source in ('/absolute.cs', '../outside.cs', 'C:/foreign.cs'):
        with pytest.raises(ValueError):
            planner.build_plan(tmp_path, [source])
