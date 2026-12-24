"""Build a script-free Xcode project around reviewed Swift package sources."""

import json
import plistlib
import re

WASTE_APP = "app-bd1e24c03013ac"
WASTE_SHARED = '''
import SwiftUI
import WasteCalendarCore
import WasteCalendarUI

private var catalog: WasteCalendar {
    // This resource comes from the reviewed demo fixture and ships with both targets.
    try! WasteCalendar(csv: Data(contentsOf: Bundle.main.url(forResource: "demo", withExtension: "csv")!))
}

private var calendar: Calendar {
    var calendar = Calendar(identifier: .gregorian)
    calendar.timeZone = TimeZone(identifier: "Asia/Seoul")!
    return calendar
}
'''
WASTE_MAIN = '''
@main struct WasteCalendarDemo: App {
    var body: some Scene {
        WindowGroup {
            WasteCalendarAppView(catalog: catalog, store: FileSettingsStore(directory:
                URL.applicationSupportDirectory.appendingPathComponent("WasteCalendar")), calendar: calendar)
        }
    }
}
'''
WASTE_WIDGET = '''
import WidgetKit

@main struct WasteCalendarDemoWidget: Widget {
    var body: some WidgetConfiguration {
        WasteWidget.configuration(provider: WasteWidgetProvider(catalog: catalog,
            store: InMemorySettingsStore(UserSettings(selectedArea: catalog.areas.first?.id)),
            calendar: calendar))
    }
}
'''


PLATFORMS = {"ios": "iOS", "macos": "macOS", "watchos": "watchOS", "tvos": "tvOS", "visionos": "visionOS"}
SETTINGS = {"swift": ("define", "enableUpcomingFeature", "enableExperimentalFeature"), "c": ("define", "headerSearchPath"),
            "cxx": ("define", "headerSearchPath"), "linker": ("linkedFramework", "linkedLibrary")}


def static_package(data):
    """A `swift package dump-package` answer as a Package.swift with fixed values only. Anything that could run or
    fetch other code while building (dependency, plugin, macro, binary, compiler flag) is refused, and so is anything unknown."""
    def word(value, path=False):
        if (not isinstance(value, str) or not re.fullmatch(r"\w[\w .+=/-]{0,199}|\.", value)
                or not path and "/" in value or ".." in value.split("/")):
            raise ValueError("unsupported package value")
        return json.dumps(value, ensure_ascii=False)

    def words(values, path=False):
        return "[" + ", ".join(word(value, path) for value in values) + "]"

    def only(row, *names):
        # Empty values of keys this does not know say nothing. Others could, so they are refused.
        if any(value not in (None, [], {}) for key, value in row.items() if key not in names):
            raise ValueError("unsupported package part")

    def when(row):
        if not row:
            return ""
        only(row, "platformNames", "config")
        parts = ["platforms: [" + ", ".join("." + PLATFORMS[name] for name in row["platformNames"]) + "]"] if row.get("platformNames") else []
        if row.get("config"):
            parts.append("configuration: ." + {"debug": "debug", "release": "release"}[row["config"]])
        return f", .when({', '.join(parts)})" if parts else ""

    def dependency(row):
        (kind, (name, condition)), = row.items()
        if kind not in ("byName", "target"):
            raise ValueError("outside package dependency")
        inner = when(condition)
        return f".{kind}(name: {word(name)}{', condition: ' + inner[2:] if inner else ''})"

    def resource(row):
        only(row, "path", "rule", "localization")
        (rule, detail), = row["rule"].items()
        if rule not in ("process", "copy") or detail:
            raise ValueError("unsupported package resource")
        return f".{rule}({word(row['path'], True)})"

    def setting(row):
        only(row, "tool", "kind", "condition")
        (kind, value), = row["kind"].items()
        if row["tool"] == "swift" and kind == "swiftLanguageMode":
            return f".swiftLanguageMode(.version({word(value['_0'])}){when(row.get('condition'))})"
        if row["tool"] == "swift" and kind == "defaultIsolation" and value == {"_0": "MainActor"}:
            return f".defaultIsolation(MainActor.self{when(row.get('condition'))})"
        if kind not in SETTINGS[row["tool"]]:
            raise ValueError("unsupported package setting")
        return f".{kind}({word(value['_0'], kind == 'headerSearchPath')}{when(row.get('condition'))})"

    only(data, "name", "defaultLocalization", "platforms", "products", "targets", "swiftLanguageVersions", "toolsVersion", "packageKind", "traits")
    if [row for row in data.get("traits") or [] if row.get("name") != "default" or row.get("enabledTraits")]:
        raise ValueError("unsupported package traits")
    version = data["toolsVersion"]["_version"]
    if not re.fullmatch(r"\d{1,2}\.\d{1,2}(\.\d{1,2})?", version):
        raise ValueError("unsupported tools version")
    targets, products = [], []
    for row in data["targets"]:
        only(row, "name", "type", "dependencies", "path", "exclude", "sources", "resources", "settings", "publicHeadersPath", "packageAccess")
        if row["type"] not in ("regular", "executable", "test"):
            raise ValueError("plugin, macro or binary target")
        if row["type"] == "test":  # the tests already ran, and nothing installed contains them
            continue
        groups = {tool: [setting(item) for item in row.get("settings") or [] if item["tool"] == tool] for tool in SETTINGS}
        if sum(map(len, groups.values())) != len(row.get("settings") or []):
            raise ValueError("unsupported package setting")
        parts = [f"name: {word(row['name'])}", "dependencies: [" + ", ".join(map(dependency, row.get("dependencies") or [])) + "]"]
        parts += [f"path: {word(row['path'], True)}"] if row.get("path") else []
        parts += [f"exclude: {words(row['exclude'], True)}"] if row.get("exclude") else []
        parts += [f"sources: {words(row['sources'], True)}"] if row.get("sources") else []
        parts += ["resources: [" + ", ".join(map(resource, row["resources"])) + "]"] if row.get("resources") else []
        parts += [f"publicHeadersPath: {word(row['publicHeadersPath'], True)}"] if row.get("publicHeadersPath") else []
        parts += [f"{name}: [{', '.join(groups[tool])}]" for tool, name in (("c", "cSettings"), ("cxx", "cxxSettings"), ("swift", "swiftSettings"), ("linker", "linkerSettings")) if groups[tool]]
        # The Xcode project compiles Sources/InstallApp itself. Left in the package, an executable of the same name gives Xcode
        # two schemes called InstallApp, and it builds the package's one: no app, only a program in the Debug folder.
        if row["type"] != "executable":
            targets.append(f".target({', '.join(parts)})")
    for row in data["products"]:
        only(row, "name", "type", "targets")
        (kind, detail), = row["type"].items()
        if kind == "library":
            style = {"automatic": "", "static": "type: .static, ", "dynamic": "type: .dynamic, "}[detail[0]]
            products.append(f".library(name: {word(row['name'])}, {style}targets: {words(row['targets'])})")
        elif kind == "executable":
            continue
        else:
            raise ValueError("unsupported package product")
    head = [f"name: {word(data['name'])}"]
    head += [f"defaultLocalization: {word(data['defaultLocalization'])}"] if data.get("defaultLocalization") else []
    if data.get("platforms"):
        for row in data["platforms"]:
            only(row, "platformName", "version")
        head.append("platforms: [" + ", ".join(f".{PLATFORMS[row['platformName']]}({word(row['version'])})" for row in data["platforms"]) + "]")
    head += ["products: [\n        " + ",\n        ".join(products) + "\n    ]", "targets: [\n        " + ",\n        ".join(targets) + "\n    ]"]
    if data.get("swiftLanguageVersions"):
        label = "swiftLanguageModes" if int(version.split(".")[0]) >= 6 else "swiftLanguageVersions"
        head.append(f"{label}: [" + ", ".join(f".version({word(item)})" for item in data["swiftLanguageVersions"]) + "]")
    return f"// swift-tools-version:{version}\nimport PackageDescription\n\nlet package = Package(\n    " + ",\n    ".join(head) + "\n)\n"


class Project:
    def __init__(self):
        self.objects = {}

    def add(self, isa, **values):
        key = f"{len(self.objects) + 1:024X}"
        self.objects[key] = dict(isa=isa, **values)
        return key

    def configuration(self, **settings):
        config = self.add("XCBuildConfiguration", name="Release", buildSettings=settings)
        return self.add("XCConfigurationList", buildConfigurations=[config], defaultConfigurationName="Release")

    def file(self, path, group, file_type=None):
        key = self.add("PBXFileReference", path=str(path), sourceTree="<group>",
                       **({"explicitFileType": file_type} if file_type else {}))
        self.objects[group]["children"].append(key)
        return key

    def phase(self, isa, files, **values):
        return self.add(isa, files=files, buildActionMask=2147483647, runOnlyForDeploymentPostprocessing=0, **values)

    def target(self, name, bundle_id, files, resources, products, package, libraries, *, widget=False):
        extension = "appex" if widget else "app"
        product_type = "app-extension" if widget else "application"
        product = self.add("PBXFileReference", path=f"{name}.{extension}", sourceTree="BUILT_PRODUCTS_DIR",
                           explicitFileType=f"wrapper.{extension if widget else 'application'}")
        self.objects[products]["children"].append(product)
        dependencies = [self.add("XCSwiftPackageProductDependency", package=package, productName=library)
                        for library in libraries]
        phases = [
            self.phase("PBXSourcesBuildPhase", [self.add("PBXBuildFile", fileRef=file) for file in files]),
            self.phase("PBXResourcesBuildPhase", [self.add("PBXBuildFile", fileRef=file) for file in resources]),
            self.phase("PBXFrameworksBuildPhase", [self.add("PBXBuildFile", productRef=dep) for dep in dependencies]),
        ]
        settings = dict(PRODUCT_NAME=name, PRODUCT_BUNDLE_IDENTIFIER=bundle_id,
                        GENERATE_INFOPLIST_FILE="YES", CODE_SIGN_STYLE="Automatic",
                        CURRENT_PROJECT_VERSION="1", MARKETING_VERSION="1.0")
        if widget:
            settings.update(INFOPLIST_FILE="InstallEntry/Widget.plist", APPLICATION_EXTENSION_API_ONLY="YES",
                            SKIP_INSTALL="YES")
        else:
            settings.update(INFOPLIST_KEY_UILaunchScreen_Generation="YES",
                            INFOPLIST_KEY_CFBundleDisplayName="배출 달력" if bundle_id.endswith(WASTE_APP) else name)
        return self.add("PBXNativeTarget", name=name, productName=name,
                        productReference=product, productType=f"com.apple.product-type.{product_type}",
                        buildConfigurationList=self.configuration(**settings), buildPhases=phases,
                        buildRules=[], dependencies=[], packageProductDependencies=dependencies)


def integrate(folder, app, name=None):
    """Known demo adapter. Other apps can supply reviewed entry sources in InstallApp/InstallWidget.

    name: what the Home Screen shows. Given for apps developed here, which are Korean first."""
    staging = folder / "InstallEntry"
    staging.mkdir()
    if app == WASTE_APP:
        fixture = folder / "Tests/WasteCalendarCoreTests/Fixtures/demo.csv"
        if not fixture.is_file():
            raise ValueError("approved demo fixture missing")
        package_file = folder / "Package.swift"
        package = package_file.read_text()
        marker = '\n    name: "WasteCalendarCore",'
        if package.count(marker) != 1 or "platforms:" in package:
            raise ValueError("unsupported WasteCalendar package")
        package_file.write_text(package.replace(marker, marker + '\n    platforms: [.iOS("17.0")],', 1))
        (staging / "App.swift").write_text(WASTE_SHARED + WASTE_MAIN)
        (staging / "Widget.swift").write_text(WASTE_SHARED + WASTE_WIDGET)
        app_files, widget_files = [staging / "App.swift"], [staging / "Widget.swift"]
        resources = [fixture]
        libraries = ["WasteCalendarCore", "WasteCalendarUI"]
    else:
        # Entry targets compile reviewed sources and import the package product named InstallCore.
        app_files = sorted((folder / "Sources/InstallApp").glob("**/*.swift"))
        widget_files = sorted((folder / "Sources/InstallWidget").glob("**/*.swift"))
        if not app_files or not (folder / "Package.swift").is_file():
            raise ValueError("missing reviewed install targets")
        libraries, resources = ["InstallCore"], []
    (staging / "Widget.plist").write_bytes(plistlib.dumps({
        "NSExtension": {"NSExtensionPointIdentifier": "com.apple.widgetkit-extension"},
    }))
    project = Project()
    products = project.add("PBXGroup", name="Products", children=[], sourceTree="<group>")
    root = project.add("PBXGroup", children=[products], sourceTree="<group>")
    package = project.add("XCLocalSwiftPackageReference", relativePath=".")
    bundle_id = f"app.papercode.{app}"
    resource_refs = [project.file(path.relative_to(folder), root) for path in resources]
    assets = folder / "Sources/InstallApp/Assets.xcassets"
    app_resources = list(resource_refs)
    if assets.is_dir():
        app_resources.append(project.file(assets.relative_to(folder), root, "folder.assetcatalog"))
    privacy = folder / "Sources/InstallApp/PrivacyInfo.xcprivacy"
    if privacy.is_file():
        app_resources.append(project.file(privacy.relative_to(folder), root, "text.xml"))
    app_target = project.target("InstallApp", bundle_id,
                                [project.file(path.relative_to(folder), root) for path in app_files],
                                app_resources, products, package, libraries)
    targets = [app_target]
    if app == "app-99ee7b96c18418":
        config = project.objects[app_target]["buildConfigurationList"]
        for key in project.objects[config]["buildConfigurations"]:
            project.objects[key]["buildSettings"]["INFOPLIST_KEY_NSFaceIDUsageDescription"] = (
                "Unlock your private notes with Face ID. Face ID로 잠긴 메모를 엽니다.")

    if assets.is_dir():
        config = project.objects[app_target]["buildConfigurationList"]
        for key in project.objects[config]["buildConfigurations"]:
            project.objects[key]["buildSettings"]["ASSETCATALOG_COMPILER_APPICON_NAME"] = "AppIcon"
    if widget_files:
        widget_target = project.target("InstallWidget", bundle_id + ".widget",
                                       [project.file(path.relative_to(folder), root) for path in widget_files],
                                       resource_refs, products, package, libraries, widget=True)
        targets.append(widget_target)
    if name:
        for target in targets:
            for key in project.objects[project.objects[target]["buildConfigurationList"]]["buildConfigurations"]:
                project.objects[key]["buildSettings"]["INFOPLIST_KEY_CFBundleDisplayName"] = name
    root_project = project.add(
        "PBXProject", compatibilityVersion="Xcode 14.0", mainGroup=root, productRefGroup=products,
        buildConfigurationList=project.configuration(SDKROOT="iphoneos", IPHONEOS_DEPLOYMENT_TARGET="17.0",
                                                      SWIFT_VERSION="5.0", TARGETED_DEVICE_FAMILY="1"),
        packageReferences=[package], targets=targets, developmentRegion="ko" if name else "en",
        knownRegions=["ko", "en", "Base"] if name else ["en", "Base"], projectDirPath="", projectRoot="",
    )
    if widget_files:
        reference = project.add("PBXContainerItemProxy", containerPortal=root_project, proxyType=1,
                                remoteGlobalIDString=widget_target, remoteInfo="InstallWidget")
        target = project.objects[app_target]
        target["dependencies"].append(project.add("PBXTargetDependency", target=widget_target, targetProxy=reference))
        embed = project.add("PBXBuildFile", fileRef=project.objects[widget_target]["productReference"],
                            settings={"ATTRIBUTES": ["RemoveHeadersOnCopy"]})
        target["buildPhases"].append(project.phase("PBXCopyFilesBuildPhase", [embed], name="Embed App Extensions",
                                                  dstPath="", dstSubfolderSpec=13))
    path = folder / "Install.xcodeproj"
    path.mkdir()
    (path / "project.pbxproj").write_bytes(plistlib.dumps({
        "archiveVersion": "1", "objectVersion": "56", "objects": project.objects, "rootObject": root_project,
    }))
    return path
