// SPDX-License-Identifier: GPL-2.0-or-later
// CUSA43942 01.00. RVAs are relative to the relocated main image.
#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <span>
#include <string_view>

#include <openssl/sha.h>

namespace Show24Base {

inline constexpr uint64_t GameManager = 0x325ee48;
inline constexpr uint64_t OnlineRoot = 0x325dcc0;
inline constexpr size_t PrimaryNetmgr = 0x18;
inline constexpr size_t EndReason = 0x1b0;
inline constexpr size_t Listener = 0x30;
inline constexpr size_t Sink = 0x38;
inline constexpr size_t Rdp = 0x40;
inline constexpr size_t Connection = 0x48;
inline constexpr size_t Stream = 0x58;
inline constexpr size_t NetmgrSessionId = 0xa8;
inline constexpr size_t RdpFlags = 0x8b0;
inline constexpr size_t ConnectionListener = 0x168;
inline constexpr size_t ConnectionEndpoint = 0x1a0;

// The native game retains ownership of both wire codecs. The engine reads the relocated
// descriptor object at open and observes only lifecycle state for results.
inline constexpr size_t DescriptorWireSessionId = 18;
inline constexpr size_t DescriptorWireLaneWidth = 1 + 4 * sizeof(uint32_t);
inline constexpr size_t DescriptorWireSecondId = 18 + 16 + 8 + DescriptorWireLaneWidth;
inline constexpr size_t DescriptorSessionId = 0x48;
inline constexpr size_t DescriptorSecondId = 0x80;
inline constexpr size_t ScoreInfoWireRecord = 16; // raw v11 record follows the ID
inline constexpr unsigned ScoreRecordVersion = 11; // upload wrapper alone prefixes it

inline constexpr size_t Endpoint = 8; // in a descriptor or a GameSession message
inline constexpr size_t EndpointIp = 0x10;
inline constexpr size_t EndpointPort = 0x30;
inline constexpr size_t SessionConnectValue = 0x40;

inline constexpr uint64_t JoinMatchBeginSlot = 0x2a2b7d8;
inline constexpr uint64_t JoinMatchBegin = 0xaa77d0;
inline constexpr uint64_t NetmgrOpenSlot = 0x2a1f2a8;
inline constexpr uint64_t NetmgrOpen = 0x91b880;
// OnlineRoot + 0x18 holds the derived manager, whose Open is an override.
inline constexpr uint64_t PrimaryNetmgrOpenSlot = 0x2a2d2b8;
inline constexpr uint64_t PrimaryNetmgrOpen = 0xad3210;
inline constexpr std::array<uint64_t, 4> BallgameSlots{0x2a595e0, 0x2a5c458, 0x2a75400, 0x2acf770};
inline constexpr uint64_t Ballgame = 0xe329f0;
inline constexpr uint64_t GameSession = 0x91ca00;
inline constexpr uint64_t NetmgrTeardown = 0x91c9a0;
inline constexpr uint64_t NetmgrClose = 0x91c870;
inline constexpr uint64_t LocalAddressCtor = 0x1681bd0;
inline constexpr uint64_t MakeRdp = 0x91bcd0;
inline constexpr uint64_t ConnectRdp = 0x168fec0;
inline constexpr uint64_t SetSink = 0x168b770;
inline constexpr uint64_t AddRef = 0x168a840;
inline constexpr uint64_t ListenerVtable = 0x2a2d2e0;
inline constexpr uint64_t ListenerConnected = 0xad3430;
inline constexpr uint64_t ListenerDisconnected = 0xad3480;
inline constexpr uint64_t EndLabels = 0x20ec090;

inline constexpr size_t GameSessionPrologueSize = 15;
inline constexpr size_t TeardownPrologueSize = 14;

struct VtableCheck { uint64_t slot; uint64_t routine; };

inline constexpr VtableCheck Vtables[]{
    {JoinMatchBeginSlot, JoinMatchBegin}, {NetmgrOpenSlot, NetmgrOpen},
    {PrimaryNetmgrOpenSlot, PrimaryNetmgrOpen},
    {BallgameSlots[0], Ballgame}, {BallgameSlots[1], Ballgame},
    {BallgameSlots[2], Ballgame}, {BallgameSlots[3], Ballgame},
    {0x2a2b7e0, 0xaa7bf0}, {0x2a2c000, 0xaa9aa0}, {0x2a2be60, 0xaa8eb0},
    {0x2a2bec8, 0xaa8fc0}, {0x2a2bab8, 0xaace60}, {0x2a414f8, 0xc760b0},
    {ListenerVtable + 0x00, 0xad33b0}, {ListenerVtable + 0x08, 0xad33c0},
    {ListenerVtable + 0x10, 0xad3410}, {ListenerVtable + 0x18, 0xad3420},
    {ListenerVtable + 0x20, ListenerConnected}, {ListenerVtable + 0x28, ListenerDisconnected},
};

struct ByteCheck {
    uint64_t rva;
    size_t length;
    std::string_view sha256;
};

inline constexpr ByteCheck Bytes[]{
    {GameSession, 15, "0642504f705bb010f13078c9e9395563e08d831d8dc4e7d53f0e1b7f1034d6a9"},
    {NetmgrTeardown, 14, "0774910c0c892d070cd52033c1b57fce7fa7d5c2d665acd858e965311ca72537"},
    // game manager global xref.
    {0xaa77f9, 7, "4da24d28e6a9c8419a1e0e1a502a078ff5df23b7a0745a3197381ba534c81d03"},
    // net config vtable xref.
    {0xa46a50, 7, "be014e7f5c01f2860c028713bc3f9c3feec02287e12b8417c5e7e9eb607db4ab"},
    // primary manager accessor.
    {0x9980b0, 12, "e443af103d515757c02e9f9ba1e550bac76ff028c760104b9615072fb7222956"},
    // descriptor session ID copied into netmgr.
    {0x91b8a1, 14, "bc7af71b79228fcfca7c198b68a4b77e68298a5250aeb07c85502250c068824a"},
    // The root publishes the derived object and its constructor installs the override's vtable.
    {0x997c0f, 9, "deff9feb3131cd96567e7c38999266f0194704d5416f74debaf00bd56578ddbb"},
    {0xad3020, 10, "6eefdabf284eb744b4850afe788988d3e7da6b5f7873c63eea12e66690beaaa5"},
    {0xad3245, 14, "bc7af71b79228fcfca7c198b68a4b77e68298a5250aeb07c85502250c068824a"},
    // GameSession type and native dispatch.
    {0x2c163c8, 4, "d88653f4a9bf3680b1a7f4a48f63fab514a7ae615b4cf6985d8d26d02ff42784"},
    {0x91bee8, 5, "284809e33c67fbc42ed60d2356be81051253f54f27a6c59420eae81dd3307859"},
    // four-argument RDP initializer.
    {0x91bce4, 12, "03b42915a9e1a13a054c71225c3cbcb163d08924c6b6943cc66bb44de1f8cfdc"},
    // RDP construction binds the gameplay socket on the caller's thread.
    {0x168f6c5, 5, "8c572c3a6f93c6525ab6d4f4dc98f7e28194681fd5d087a3a50c09f36f600d4f"},
    {0x167fb89, 5, "87b1f5a57942b91b8c108106ba0fd3f7217d5e0450093ec59e5a3c2cce1c3a76"},
    // DTLS flag provenance and use.
    {0x91bd1b, 11, "2852903a95f0c0c2b5aa4942b617c6738144a2adffc4d95f6cecdd4f3f79ef43"},
    {0x1690055, 13, "1e5bc8f705e1178340880fbb37118080edf62153c43e41f9bdeafa3e3e7dd664"},
    // session endpoint and native sink/ref helpers.
    {0x91ca57, 18, "ab77d47ff847b74969edf7826020a4cdebe32c5f6e161e0de44b930682dae882"},
    {0x91ca68, 30, "bc595ea6e7beb26759c0d1a20800490a9324fca5fa1fb9807b0e1f7bb0901444"},
    // local port constructor and default sink references.
    {0x1681bd9, 7, "6c9c1f3dcf3be3452c718c59b36e936c15ca55ed471ae8958abc2163ecc60703"},
    {0x168b773, 7, "edb335886e7f5533bf3b3f5168f230bd361be95719bf45b60ed17bcd07f411f3"},
    // native refcount operations.
    {0x168a840, 5, "f855f5a165e976f858b36d48e785e3416e1962aad811e392a2c7616e66ba1895"},
    {0x168a850, 13, "8527a39be37c896b835a9952603038547d34a056862cec26413108ebbcd461cf"},
    // listener publish, admission and late disconnect.
    {0xad31d7, 21, "bd6f8338faddea7da4447a4df8993674330cc08425022af2a641284020e2cc65"},
    {0x1690586, 27, "9685af77fe6958dcf0c7c3e543719e5262f7273e60489a6c4b276c454c1e71fd"},
    // The RDP connection borrows the listener and keeps the remote endpoint for slot +0x18.
    {0x168b2b2, 11, "c6afbb0534bfe62726c07a58cb55d3ca1d5280a36f4fd487b23ad97c5d92bf99"},
    {0x168b319, 14, "e8bba942580713f44075da9de44085b9f3fbb6e65adf8a9a0e6951f4d728a5c8"},
    {0x168b895, 11, "2cdf13c1c01a8258dc6a2ec38c138093dbff3a2ee4df725bebc0713a8dc3ffb6"},
    {0xad3420, 3, "251447ee91a9067dcd6ab96703133f617565974cd6c4819021760c4688c91abf"},
    {0x168f5cc, 7, "715883aeafe380c39a28e0487d723459ebffd2d337f8302e80235e0c241f87e9"},
    {0x168fb23, 21, "cd01da471c519cab363ccd20b6c88d62d8ee86adab602dd84936a8ab30658662"},
    // listener callback and deletion.
    {0x2a2d2d0, 16, "374708fff7719dd5979ec875d56cd2286f6d3cf7ec317a3b25632aab28ec37bb"},
    {0xad3430, 7, "257b849d5f2ac2bab5a2bd1f209959e3c9032b03f0b4a3602e384c2b13b58b55"},
    {0x91c9c4, 23, "8cd372026496868e6cc4db6aa354b39d386f90c00702136f5273e73306505c25"},
    // native failure flags.
    {0x91c118, 15, "907f2764d6bb03c33f73f790627681c2c1ec44660520f566f1c70d639f348fbb"},
    // descriptor versioned fields, followed by the second ID.
    {0x162fcdc, 17, "90ff7350a07a82112029c4db8b999ab66c7bcb19e96dc2c11037b0d490ce5218"},
    {0x162ff3b, 4, "97ea0e41ca814c19cabc70e980c417bfc46926234f6baefc18adaed0b9877a95"},
    {0x162ff6d, 6, "b7cdd949a8e8d3d76acf1e8755572083845c5496ed3029058f8d2bd34992e5d9"},
    {0x162ff99, 6, "42db08f923d624f03c5774ff0fed2bff5f19e3aa6b17f3910e553c546ebe8715"},
    {0x162ffb1, 5, "b0a03fb6f5880a14b93f3128ac0de8a19e9cba961d440c5e3e75685f23d82821"},
    {0x162ffc1, 5, "2f1a439b5ad438f75ab2c35cf99bd6fbfb38093fcdcbfeda76eac40352e2cc4d"},
    {0x162ffca, 20, "a1872080dd05b932b621d8162146f03205ee82b132fe1d2f10bb3cfa21bdbe4a"},
    // ScoreInfo ID and unprefixed record; upload version and shared writer.
    {0x162ceee, 16, "0fc832786ae76d25928eae19bfb978198e5d6f67de6d8750dbc8b53b36f7280d"},
    {0x162cf09, 5, "16951a81c563d7090fda3c173ade7f29dc6c2cd249dcfd8ce0e728ba7870d2f7"},
    {0x9f1cac, 10, "5038f975df499f6fe4688d3a79d9221379dd3237b843ea09470586b8ed33631b"},
    {0x9f1cd6, 5, "1fb326db697844495f26f487451517913432e83059e1fe7dedaa293488eb5fb1"},
    // end reason table displacements.
    {0x20ec090, 8, "76cad106ff705763bd58dbc06dcf2c5ea8df995765436821bc8d264e64e8c750"},
    // native lineup command ID and arguments.
    {0x2a414f0, 8, "1b06af945ab4ee4a46bae941f142bcf03e7941edfbc261659bf52fa27437b438"},
    {0x211e62f, 5, "5c192cbf1b9aaea38dd49d1db44950d5895ab3f57937feb753638fe7bff18a4f"},
    {0x2057a70, 5, "c803d6f773ce02eb9549fedc7a95744aafc95f205ba7ec4eb590ab242cb024b0"},
};

// Returns the first incompatible RVA, or zero for a verified relocated image.
template <typename Read>
uint64_t Verify(uintptr_t base, Read read, std::span<const ByteCheck> byte_checks = Bytes) {
    for (const auto& check : Vtables) {
        uint64_t actual{};
        if (!read(check.slot, &actual, sizeof(actual)) || actual != base + check.routine) {
            return check.slot;
        }
    }
    constexpr std::string_view hex = "0123456789abcdef";
    for (const auto& check : byte_checks) {
        std::array<unsigned char, 32> actual{};
        std::array<unsigned char, SHA256_DIGEST_LENGTH> digest{};
        if (check.length > actual.size() || check.sha256.size() != 2 * digest.size() ||
            !read(check.rva, actual.data(), check.length) ||
            !SHA256(actual.data(), check.length, digest.data())) {
            return check.rva;
        }
        for (size_t i = 0; i < digest.size(); ++i) {
            const auto byte = digest[i];
            if (check.sha256[2 * i] != hex[byte >> 4] || check.sha256[2 * i + 1] != hex[byte & 15]) {
                return check.rva;
            }
        }
    }
    return 0;
}

} // namespace Show24Base
