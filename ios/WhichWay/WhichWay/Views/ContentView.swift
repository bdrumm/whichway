import SwiftUI

struct ContentView: View {
    @Environment(DataService.self) private var data
    @Environment(PresetStore.self) private var presets
    @Environment(\.scenePhase) private var scenePhase
    /// The first launch: the welcome sheet says that sharing trips is on, with the switch to turn it off.
    @State private var welcome = !WelcomeView.shown
    @State private var selectedTab = 0

    var body: some View {
        TabView(selection: $selectedTab) {
            PlannerView().tabItem { Label("Go", systemImage: "tram.fill") }.tag(0)
            LineBoardView().tabItem { Label("Route", systemImage: "point.topleft.down.to.point.bottomright.curvepath") }.tag(1)
            SettingsView().tabItem { Label("Settings", systemImage: "gearshape") }.tag(2)
        }
        .sheet(isPresented: $welcome) { WelcomeView() }
        .onChange(of: OutlookService.shared.pendingTrip) { _, pending in
            if pending != nil { selectedTab = 0 }
        }
        .onChange(of: scenePhase) { _, phase in
            switch phase {
            case .active:
                data.start(); data.refreshIfStale()
                Task { await OutlookService.shared.refresh(presets: presets.presets, data: data) }
            case .background: if TripRecorder.shared.phase == nil { data.stop() }     // a route in progress keeps polling
            default: break
            }
        }
    }
}
