// SPDX-License-Identifier: GPL-2.0-or-later
// Stock menu pairing rules, independent of the guest and the transport.
#pragma once

#include <algorithm>
#include <array>
#include <string>
#include <string_view>
#include <vector>

#include "show24_relay_rule.h"
#include "show24_versus_rule.h"

namespace Show24Pvp {

using Show24Versus::Role;
using MatchId = std::array<uint8_t, Show24Relay::GameIdBytes>;
inline constexpr double MaxLifetime = 900;
inline constexpr double TeardownGrace = 10;

struct Fixture {
    std::string match_id;
    MatchId id{};
    Role role{};
    uint32_t relay_addr{}; // host byte order
    uint16_t relay_port{};
    double expires_in{};
    std::string credential;
};

inline bool ParseMatchId(std::string_view text, MatchId& id) {
    if (text.size() != 2 * id.size()) {
        return false;
    }
    const auto hex = [](char ch) {
        constexpr std::string_view digits{"0123456789abcdef"};
        const auto at = digits.find(ch);
        return at == digits.npos ? -1 : static_cast<int>(at);
    };
    for (size_t i = 0; i < id.size(); ++i) {
        const int high = hex(text[2 * i]);
        const int low = hex(text[2 * i + 1]);
        if (high < 0 || low < 0) {
            return false;
        }
        id[i] = static_cast<uint8_t>(high * 16 + low);
    }
    return true;
}

inline bool CheckFixture(std::string_view match, std::string_view role, std::string_view host,
                         int64_t port, std::string_view credential, double expiry,
                         std::string_view control, Fixture& out, std::string& why) {
    Fixture f;
    if (control != "stock" || !ParseMatchId(match, f.id) ||
        (role != "host" && role != "join") || !(expiry > 0 && expiry <= MaxLifetime)) {
        why = "expected a stock fixture with a match id, role and bounded lifetime";
        return false;
    }
    if (!Show24Versus::ParseAddress(host, f.relay_addr) ||
        !Show24Versus::IsUnicast(f.relay_addr) || f.relay_addr == Show24Versus::VirtualPeer ||
        port < 1 || port > 65535) {
        why = "invalid relay endpoint";
        return false;
    }
    Show24Relay::Credential parsed;
    if (!Show24Relay::ParseCredential(credential, parsed, why)) {
        return false;
    }
    f.role = role == "host" ? Role::Host : Role::Join;
    if ((parsed.role == 1) != (f.role == Role::Host) || parsed.game != f.id) {
        why = "relay credential belongs to another match or role";
        return false;
    }
    f.match_id = match;
    f.credential = credential;
    f.relay_port = static_cast<uint16_t>(port);
    f.expires_in = expiry;
    out = std::move(f);
    return true;
}

enum class Phase { Idle, Armed, Stock, Leg, Playing, Teardown };

struct State {
    Phase phase = Phase::Idle;
    Phase gone_from = Phase::Leg;
    Fixture fixture;
    std::vector<MatchId> retired;
    double deadline{};
    double gone_since{};

    bool Pending() const {
        return phase == Phase::Armed || phase == Phase::Stock;
    }
    bool HasLeg() const {
        return phase == Phase::Leg || phase == Phase::Playing || phase == Phase::Teardown;
    }
};

inline bool CanAdmitPairedPeer(const State& state, const MatchId& listener_match,
                               const MatchId& stream_match, uint64_t listener_generation,
                               uint64_t bound_generation, bool own_ready_relay,
                               bool expected_endpoint) {
    return state.phase == Phase::Leg && state.fixture.role == Role::Host &&
           listener_match == state.fixture.id && stream_match == listener_match &&
           listener_generation != 0 && listener_generation == bound_generation &&
           own_ready_relay && expected_endpoint;
}

inline bool OnOffer(State& state, const Fixture& fixture, double now) {
    if (state.phase != Phase::Idle ||
        std::ranges::find(state.retired, fixture.id) != state.retired.end()) {
        return false;
    }
    state.fixture = fixture;
    state.deadline = now + fixture.expires_in;
    state.phase = Phase::Armed;
    return true;
}

inline void Retire(State& state) {
    if (state.phase != Phase::Idle) {
        state.retired.push_back(state.fixture.id);
    }
    state.phase = Phase::Idle;
    state.fixture = {};
}

inline bool CanAcknowledge(const State& state, bool ready, double now) {
    return state.Pending() && ready && now < state.deadline;
}

inline bool OnOpen(State& state, bool from_join_match, const MatchId& id, bool own_endpoint,
                   bool ready, double now) {
    if (state.phase != Phase::Armed || !from_join_match || !own_endpoint ||
        state.fixture.id != id || !CanAcknowledge(state, ready, now)) {
        return false;
    }
    state.phase = Phase::Stock;
    return true;
}

enum class SessionAction { Stock, Start, Refuse, Duplicate };

inline SessionAction OnSession(State& state, bool own_stream, bool virtual_peer, bool ready,
                               double now) {
    if (!own_stream) {
        return SessionAction::Stock;
    }
    if (state.HasLeg()) {
        return SessionAction::Duplicate;
    }
    if (state.phase != Phase::Stock) {
        return SessionAction::Stock;
    }
    state.phase = Phase::Leg; // consume before the native allocation or connect can reenter
    if (!virtual_peer || !ready || now >= state.deadline) {
        return SessionAction::Refuse;
    }
    return SessionAction::Start;
}

inline bool OnBallgame(State& state, bool own_stream) {
    if (state.phase != Phase::Leg || !own_stream) {
        return false;
    }
    state.phase = Phase::Playing;
    return true;
}

inline bool OnLegCheck(State& state, bool up, double now) {
    if (!state.HasLeg()) {
        return false;
    }
    if (up) {
        if (state.phase == Phase::Teardown) {
            state.phase = state.gone_from;
        }
        return false;
    }
    if (state.phase != Phase::Teardown) {
        state.gone_from = state.phase;
        state.phase = Phase::Teardown;
        state.gone_since = now;
    }
    return now - state.gone_since >= TeardownGrace;
}

} // namespace Show24Pvp
