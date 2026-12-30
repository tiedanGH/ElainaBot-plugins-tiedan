// 试跑驱动: 加载沙箱刚编出来的游戏库, 真的打对局, 把机器人会发出的消息和图全部记下来 (recorder.h)。
//
// 由 app/trial.py 编译, 关在隔离环境里跑。只用引擎的头文件、走引擎加载游戏的那套 C 接口, 与具体是哪个游戏无关;
// 引擎换了接口就得跟着改 (现在对应的是 MsgSenderBase 那一版)。
//
//   driver info       名称、规则、规则指令、配置项、成就; 收自由文本的地方填进探针, 看会不会原样带出来
//   driver options    收自由文本的配置项填进探针再开局
//   driver variants   每个预设指令、每个配置项的取值各开几局
//   driver computer   全部由电脑玩家对局, --players 几个
//   driver random     随机玩家发真实指令, --users 几个真人, --players 电脑补到几人;
//                     --probe 穿插回显探针, --leave 中途随机有人退出
// 公共参数: --so 游戏库 --out 输出目录 --res 资源目录/ --avatar 头像目录/ --init 预设指令 --repeat 几局 --seconds 最多几秒 --seed 种子
// 退出码: 0 有打完的局 / 1 没有 / 2 参数不对 / 3 游戏库加载不了 / 5 崩溃 / 6 死循环

#include <algorithm>
#include <chrono>
#include <cmath>
#include <csignal>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <functional>
#include <iostream>
#include <random>
#include <set>

#include <dlfcn.h>
#include <unistd.h>

#include "game_framework/game_main.h"
#include "recorder.h"

// 游戏里故意加的等待 (每走一步停一两秒之类) 直接跳过, 不然跑不了几局。链接要带 -rdynamic, 游戏库才会用到这里的
extern "C" int nanosleep(const struct timespec*, struct timespec*) { return 0; }
extern "C" int clock_nanosleep(clockid_t, int, const struct timespec*, struct timespec*) { return 0; }
extern "C" int usleep(useconds_t) { return 0; }
extern "C" unsigned int sleep(unsigned int) { return 0; }

namespace trial {

using namespace lgtbot::game;
using Clock = std::chrono::steady_clock;

struct Args
{
    std::string mode, so, out, res, avatar;
    uint32_t users{0}, players{0}, repeat{1}, seconds{20};
    uint64_t seed{1};
    bool probe{false}, leave{false};
    std::vector<std::string> options, inits;
};

// 游戏库导出的函数, 与引擎的 match_process/child_session.cc 取的是同一批
struct Api
{
    void (*info)(GameInfo*);
    uint64_t (*max_player)(const GameOptionsBase*);
    uint32_t (*multiple)(const GameOptionsBase*);
    GameOptionsBase* (*new_options)();
    void (*delete_options)(GameOptionsBase*);
    MainStageBase* (*new_stage)(MsgSenderBase*, GameOptionsBase*, GenericOptions*, MatchBase*);
    void (*delete_stage)(MainStageBase*);
    const char* (*rule_command)(const char*);
    InitOptionsResult (*init_command)(const char*, GameOptionsBase*, MutableGenericOptions*);
};

static Api api;
static GameInfo game_info;
static Recorder& rec = Recorder::Get();
static Clock::time_point deadline;

static bool Expired() { return Clock::now() >= deadline; }

static bool Load(const std::string& path)
{
    void* const lib = dlopen(path.c_str(), RTLD_NOW);
    if (!lib) {
        rec.Event({"problem", "load", dlerror()});
        return false;
    }
    const auto get = [&](auto& fn, const char* const name)
        {
            fn = reinterpret_cast<std::decay_t<decltype(fn)>>(dlsym(lib, name));
            if (!fn) {
                rec.Event({"problem", "load", std::string("没有导出 ") + name});
            }
            return fn != nullptr;
        };
    if (!(get(api.info, "GetGameInfo") && get(api.max_player, "MaxPlayerNum") && get(api.multiple, "Multiple") &&
          get(api.new_options, "NewGameOptions") && get(api.delete_options, "DeleteGameOptions") &&
          get(api.new_stage, "NewMainStage") && get(api.delete_stage, "DeleteMainStage") &&
          get(api.rule_command, "HandleRuleCommand") && get(api.init_command, "HandleInitOptionsCommand"))) {
        return false;
    }
    api.info(&game_info);
    return true;
}

using OptionsPtr = std::unique_ptr<GameOptionsBase, void (*)(GameOptionsBase*)>;
static OptionsPtr NewOptions() { return OptionsPtr(api.new_options(), api.delete_options); }

// ==================== 对局 ====================

class Game
{
  public:
    explicit Game(const Args& args) : args_(args), options_(NewOptions()), mutable_(game_info.default_generic_options_), stage_(nullptr, api.delete_stage) {}

    // 套上预设指令和配置, users 个真人, 电脑补到 players 人 (0 = 按预设指令或默认值)
    bool Start(const uint32_t users, const uint32_t players)
    {
        rec.Command("开局", true);
        for (const std::string& init : args_.inits) {
            if (api.init_command(init.c_str(), options_.get(), &mutable_) == INVALID_INIT_OPTIONS_COMMAND) {
                return false;
            }
        }
        for (const std::string& option : args_.options) {
            if (!options_->SetOption(option.c_str())) {
                return false;
            }
        }
        if (players != 0) {
            mutable_.bench_computers_to_player_num_ = players;
        }
        ImmutableGenericOptions immutable;
        immutable.user_num_ = users;
        immutable.resource_dir_ = args_.res.c_str();
        immutable.saved_image_dir_ = args_.out.c_str();
        generic_ = GenericOptions(immutable, mutable_);
        Sender reply(users, PlayerID{0}, true);
        const uint64_t max_player = api.max_player(options_.get());
        // 游戏可能在开局时改人数 (AdaptOptions), 改了就按新的人数重来一次
        for (int i = 0; i < 2 && !stage_; ++i) {
            n_ = generic_.PlayerNum();
            if (n_ == 0 || (max_player != 0 && n_ > max_player)) {
                return false;
            }
            users_ = std::min(users, n_);
            match_ = std::make_unique<MockMatch>(n_, users_);
            stage_.reset(api.new_stage(&reply, options_.get(), &generic_, match_.get()));
            if (!stage_) {
                return false;
            }
            if (generic_.PlayerNum() != n_) {
                stage_.reset();
            }
        }
        if (!stage_) {
            return false;
        }
        left_.assign(n_, false);
        rec.Line("== 开局: 真人 " + std::to_string(users_) + ", 电脑 " + std::to_string(n_ - users_));
        stage_->HandleStageBegin();
        Routine_();
        return true;
    }

    StageErrCode Say(const uint32_t pid, const bool is_public, const std::string& msg)
    {
        rec.Command(msg, true);
        rec.Line("› " + NameOf(pid, users_) + (is_public ? " 群: " : " 私: ") + msg);
        Sender reply(users_, PlayerID{pid}, is_public);
        const StageErrCode rc = stage_->HandleRequest(msg.c_str(), pid, is_public, reply);
        Routine_();
        return rc;
    }

    void Timeout()
    {
        rec.Command("超时", true);
        rec.Line("› 超时");
        stage_->HandleTimeout();
        Routine_();
    }

    void Leave(const uint32_t pid)
    {
        rec.Command("退出", true);
        rec.Line("› " + NameOf(pid, users_) + " 退出");
        left_[pid] = true;
        stage_->HandleLeave(PlayerID{pid});
        Routine_();
    }

    // 对局中发「帮助」时机器人发出的图
    void ShowHelp()
    {
        if (!stage_->IsOver()) {
            rec.Command("帮助");
            rec.Html("帮助", std::string("## 阶段信息\n\n") + stage_->StageInfoC() + "\n\n## 当前可使用的游戏命令\n\n### 查看信息\n1. 帮助" + stage_->CommandInfoC(false), 600);
        }
    }

    void Close()
    {
        if (IsOver()) {
            std::string s = "== 打到终局, 得分";
            for (uint32_t i = 0; i < n_; ++i) {
                s += " " + NameOf(i, users_) + ":" + std::to_string(stage_->PlayerScore(PlayerID{i}));
                for (const char* const* a = stage_->VerdictateAchievements(PlayerID{i}); a && *a; ++a) {
                    s += std::string("[") + *a + "]";
                }
            }
            rec.Line(s);
        }
        rec.MatchOver(IsOver());
    }

    bool CanAct(const uint32_t pid) const { return pid < users_ && !left_[pid] && !match_->IsEliminated(pid); }
    bool IsOver() const { return stage_->IsOver(); }
    bool Done() const { return stuck_ || stage_->IsOver(); }
    uint32_t users() const { return users_; }
    MainStageBase& stage() { return *stage_; }

  private:
    // 与引擎 child_session.cc 的 Routine 相同: 每次请求之后让电脑行动, 直到都没有事可做
    void Routine_()
    {
        const uint32_t computers = n_ - users_;
        uint64_t ok = 0, acts = 0;
        for (uint32_t p = 0; !stage_->IsOver() && ok < computers; p = (p + 1) % n_) {
            if (p < users_) {
                continue;
            }
            if (++acts > 20000) {
                rec.Event({"problem", "loop", "电脑玩家行动了 20000 次还没轮到真人, 也没有结束", rec.LastCommand()});
                stuck_ = true;
                return;
            }
            if (acts % 64 == 0 && Expired()) {
                stuck_ = true;
                return;
            }
            rec.Command(NameOf(p, users_) + " 行动");
            ok = match_->IsEliminated(p) || stage_->HandleComputerAct(p, users_ == 0) == StageErrCode::OK ? ok + 1 : 0;
        }
    }

    const Args& args_;
    OptionsPtr options_;
    MutableGenericOptions mutable_;
    GenericOptions generic_;
    std::unique_ptr<MockMatch> match_;
    std::unique_ptr<MainStageBase, void (*)(MainStageBase*)> stage_;
    std::vector<bool> left_;
    uint32_t users_{0}, n_{0};
    bool stuck_{false};
};

// ==================== 随机玩家: 照着「帮助」里的格式说明编指令 ====================

struct Cmd
{
    std::string desc, format, example;
};

static std::vector<Cmd> ParseCommands(const std::string& info)
{
    static const std::string k_format = "\n    - 格式：", k_example = "\n    - 例如：";
    std::vector<Cmd> out;
    size_t prev = 0;
    for (size_t a = info.find(k_format); a != std::string::npos; a = info.find(k_format, a + 1)) {
        const size_t b = info.find(k_example, a);
        if (b == std::string::npos) {
            break;
        }
        const size_t end = std::min(info.find('\n', b + k_example.size()), info.size());
        const auto part = [&](const size_t from, const size_t to) { return Trim(std::string_view(info).substr(from, to - from)); };
        out.push_back(Cmd{part(prev, a), part(a + k_format.size(), b), part(b + k_example.size(), end)});
        prev = end;
    }
    return out;
}

// 按空格切开, 尖括号和方括号里的空格不切
static std::vector<std::string> SplitFormat(const std::string_view s)
{
    std::vector<std::string> out(1);
    int depth = 0;
    for (const char c : s) {
        depth = std::max(0, depth + (c == '<' || c == '[' ? 1 : c == '>' || c == ']' ? -1 : 0));
        if (c != ' ' || depth != 0) {
            out.back() += c;
        } else if (!out.back().empty()) {
            out.emplace_back();
        }
    }
    if (out.back().empty()) {
        out.pop_back();
    }
    return out;
}

static std::vector<std::string> SplitWords(const std::string& s)
{
    std::istringstream ss(s);
    std::vector<std::string> out;
    for (std::string w; ss >> w;) {
        out.push_back(w);
    }
    return out;
}

static std::vector<std::string> SplitChoices(const std::string& s)
{
    std::vector<std::string> out(1);
    for (const char c : s) {
        if (c == '|') {
            out.emplace_back();
        } else {
            out.back() += c;
        }
    }
    return out;
}

static std::string Join(const std::vector<std::string>& words)
{
    std::string out;
    for (const std::string& w : words) {
        out += w.empty() ? "" : (out.empty() ? "" : " ") + w;
    }
    return out;
}

// 「[…]」「<…>」里面的内容; 不是这种括号就返回空
static std::optional<std::string> Inside(const std::string& tok, const char open, const char close)
{
    return tok.size() >= 2 && tok.front() == open && tok.back() == close ? std::optional(tok.substr(1, tok.size() - 2)) : std::nullopt;
}

// 「含义：最小~最大」的范围; 自由文本返回空
static std::optional<std::pair<double, double>> ParseRange(const std::string& inner)
{
    const size_t colon = inner.rfind("：");
    if (colon == std::string::npos) {
        return std::nullopt;
    }
    const std::string range = inner.substr(colon + std::strlen("："));
    char* end = nullptr;
    const double lo = std::strtod(range.c_str(), &end);
    if (end == range.c_str() || *end != '~') {
        return std::nullopt;
    }
    const char* const begin2 = end + 1;
    const double hi = std::strtod(begin2, &end);
    return end == begin2 || *end != '\0' ? std::nullopt : std::optional(std::pair{lo, hi});
}

static bool IsFreeText(const std::string& tok)
{
    if (const auto inner = Inside(tok, '<', '>')) {
        return !ParseRange(*inner).has_value();
    }
    if (const auto inner = Inside(tok, '[', ']')) {
        const auto sub = SplitFormat(*inner);
        return !sub.empty() && sub.front().front() == '<' && IsFreeText(sub.front());
    }
    return false;
}

// 游戏自己写的参数格式, 例如「数字 圈号」「出牌 [锦囊码]」: 名称不带尖括号, 示例里也没有, 照着填没有意义
static bool IsCustomFormat(const Cmd& cmd)
{
    const std::vector<std::string> example = SplitWords(cmd.example);
    for (const std::string& tok : SplitFormat(cmd.format)) {
        const auto optional = Inside(tok, '[', ']');
        if (!optional && (tok.front() == '[' || tok.back() == ']')) {
            return true;
        }
        const std::string body = optional.value_or(tok);
        if (body.empty() || body.front() == '<' || (body.find('|') != std::string::npos && body != "|")) {
            continue;
        }
        for (const std::string& word : SplitWords(body)) {
            if (word.front() != '<' && std::ranges::find(example, word) == example.end()) {
                return true;
            }
        }
    }
    return false;
}

class RandomPlayer
{
  public:
    explicit RandomPlayer(const uint64_t seed) : rng_(seed) {}

    uint32_t Below(const uint32_t n) { return n <= 1 ? 0 : static_cast<uint32_t>(rng_() % n); }
    bool Chance(const uint32_t percent) { return Below(100) < percent; }

    template <typename Vec>
    const auto& Pick(const Vec& v) { return v[Below(static_cast<uint32_t>(v.size()))]; }

    std::string Command(const Cmd& cmd)
    {
        if (Chance(8)) {
            return cmd.example;
        }
        if (Chance(IsCustomFormat(cmd) ? 85 : 8)) {
            return Mutate(cmd.example);
        }
        const std::vector<std::string> example = SplitWords(cmd.example);
        std::vector<std::string> out;
        for (const std::string& tok : SplitFormat(cmd.format)) {
            out.push_back(Token(tok, example));
        }
        return Join(out);
    }

    // 示例变形: 数字随机换, 字母换成示例里的其他字母, 偶尔整个词换成机器人刚发过的词
    std::string Mutate(const std::string& example)
    {
        std::string letters;
        std::ranges::copy_if(example, std::back_inserter(letters), [](const unsigned char c) { return std::isalpha(c); });
        std::vector<std::string> out;
        for (const std::string& word : SplitWords(example)) {
            if (Chance(10) && !rec.Tokens().empty()) {
                out.push_back(Pick(rec.Tokens()));
                continue;
            }
            std::string s;
            for (size_t i = 0; i < word.size();) {
                size_t end = i + 1;
                if (!std::isdigit(static_cast<unsigned char>(word[i]))) {
                    s += std::isalpha(static_cast<unsigned char>(word[i])) && Chance(40) ? Pick(letters) : word[i];
                } else {
                    while (end < word.size() && std::isdigit(static_cast<unsigned char>(word[end]))) {
                        ++end;
                    }
                    const std::string run = word.substr(i, end - i);
                    if (Chance(30)) {
                        s += run;
                    } else if (run.size() <= 2) {
                        s += std::to_string(Below(static_cast<uint32_t>(std::max(10, std::atoi(run.c_str()) * 2 + 2))));
                    } else {
                        for (size_t k = 0; k < run.size(); ++k) {
                            s += static_cast<char>('0' + Below(10));
                        }
                    }
                }
                i = end;
            }
            out.push_back(s);
        }
        return Join(out);
    }

    // 按一个参数的格式编一个值, 可选的可能给空的
    std::string Token(const std::string& tok, const std::vector<std::string>& example)
    {
        if (const auto inner = Inside(tok, '<', '>')) {
            const auto range = ParseRange(*inner);
            return range ? Number_(range->first, range->second, inner->find('.') != std::string::npos) : FreeText_(example);
        }
        if (const auto inner = Inside(tok, '[', ']')) {
            static const std::string k_total = " ...(total: ";
            const auto sub = SplitFormat(*inner);
            const auto repeat = [&](const uint32_t n)
                {
                    std::vector<std::string> out(n);
                    std::ranges::generate(out, [&] { return Token(sub.front(), example); });
                    return Join(out);
                };
            if (const size_t p = inner->find(k_total); p != std::string::npos) {
                return repeat(static_cast<uint32_t>(std::atoi(inner->c_str() + p + k_total.size())));
            }
            if (inner->ends_with(" ...")) {
                return repeat(1 + Below(5));
            }
            if (inner->find('|') != std::string::npos && inner->find('<') == std::string::npos) {
                if (!inner->ends_with("...")) {
                    return Chance(6) ? "" : Pick(SplitChoices(*inner));
                }
                std::vector<std::string> out = SplitChoices(inner->substr(0, inner->size() - 3));
                std::erase_if(out, [&](const std::string&) { return !Chance(35); });
                return Join(out);
            }
            return Chance(75) && !sub.empty() ? Token(sub.front(), example) : "";
        }
        return tok.find('|') != std::string::npos ? Pick(SplitChoices(tok)) : tok;
    }

  private:
    std::string Number_(const double lo, const double hi, const bool is_float)
    {
        if (is_float) {
            return std::to_string(lo + (hi - lo) * Below(1000) / 1000.0);
        }
        const double span = hi - lo + 1;
        const double v = span <= 500 || Chance(15) ? std::floor(span * (rng_() % 1000003) / 1000003.0) : Below(Chance(60) ? 20 : 200);
        return std::to_string(static_cast<int64_t>(lo + v));
    }

    std::string FreeText_(const std::vector<std::string>& example)
    {
        const uint32_t r = Below(100);
        const auto letter = [&](const uint32_t n) { return std::string(1, static_cast<char>((Chance(50) ? 'A' : 'a') + Below(n))); };
        const auto coord = [&] { return letter(10) + std::to_string(Below(11)); };
        if (r < 30 && !example.empty()) {
            return Pick(example);
        }
        if (r < 60 && !rec.Tokens().empty()) {
            return Pick(rec.Tokens());
        }
        return r < 78 ? coord() : r < 84 ? coord() + coord() : r < 94 ? std::to_string(Below(Chance(70) ? 10 : 100)) : letter(26);
    }

    std::mt19937_64 rng_;
};

// ==================== 回显探针 ====================

// 生僻字、emoji、字母、长数字 (能带出来就能发 QQ 号; 取 int32 放得下的 10 位数, 收整数的地方也测得到)
static const std::vector<std::string> k_probe_words = {"龘龘", "🪬", "Zqx9", "1739184620"};
static const std::vector<std::string> k_probe_forms = {"龘龘", "🪬", "Zqx9", "A龘", "1龘", "龘1", "1739184620"};
// 在全部消息和图里找这些; 游戏可能改过大小写
static const std::vector<std::string> k_watch_words = {"龘", "🪬", "Zqx9", "ZQX9", "zqx9", "1739184620"};

// 把探针放进示例: 0 换掉最后一个词, 1 接在随机一个词后面, 2 插在随机位置
static std::string SpliceProbe(RandomPlayer& rnd, const std::string& example, const std::string& form, const uint32_t how)
{
    std::vector<std::string> words = SplitWords(example);
    if (words.empty()) {
        return form;
    }
    const uint32_t at = rnd.Below(static_cast<uint32_t>(words.size()));
    if (how == 0) {
        words.back() = form;
    } else if (how == 1) {
        words[at] += form;
    } else {
        words.insert(words.begin() + at + 1, form);
    }
    return Join(words);
}

// 第 at 个参数换成探针, 其余照格式编
static std::string FillProbe(RandomPlayer& rnd, const Cmd& cmd, const size_t at, const std::string& form)
{
    const std::vector<std::string> example = SplitWords(cmd.example);
    std::vector<std::string> words = SplitFormat(cmd.format);
    for (size_t i = 0; i < words.size(); ++i) {
        words[i] = i == at ? form : rnd.Token(words[i], example);
    }
    return Join(words);
}

// 每条指令的每个参数依次换成探针, 群里和私信各发一次; 数字、固定选项的位置也换, 看报错会不会带出原文
static void ProbeStage(Game& game, RandomPlayer& rnd, const uint32_t pid, const std::vector<Cmd>& cmds)
{
    const auto say = [&](const std::string& msg)
        {
            for (const bool is_public : {false, true}) {
                if (game.Done() || Expired() || !game.CanAct(pid)) {
                    return false;
                }
                game.Say(pid, is_public, msg);
            }
            return true;
        };
    for (const Cmd& cmd : cmds) {
        if (IsCustomFormat(cmd)) {
            for (const std::string& form : k_probe_forms) {
                for (uint32_t how = 0; how < 3; ++how) {
                    if (!say(SpliceProbe(rnd, cmd.example, form, how))) {
                        return;
                    }
                }
            }
        }
        const std::vector<std::string> toks = SplitFormat(cmd.format);
        for (size_t i = 0; i < toks.size(); ++i) {
            if (toks[i].find('<') == std::string::npos && toks[i].find('|') == std::string::npos) {
                continue;
            }
            for (const std::string& form : k_probe_forms) {
                if (!IsFreeText(toks[i]) && form != k_probe_forms.front()) {
                    continue;
                }
                if (!say(FillProbe(rnd, cmd, i, form))) {
                    return;
                }
            }
        }
    }
}

// 随机挑一条收自由文本的指令, 换进一个探针发出去: 有些回显要打到某个局面才会出现
static bool ProbeOnce(Game& game, RandomPlayer& rnd, const uint32_t pid, const std::vector<Cmd>& cmds)
{
    if (cmds.empty()) {
        return false;
    }
    if (const Cmd& cmd = rnd.Pick(cmds); rnd.Chance(IsCustomFormat(cmd) ? 90 : 25)) {
        game.Say(pid, rnd.Chance(35), SpliceProbe(rnd, rnd.Mutate(cmd.example), rnd.Pick(k_probe_forms), rnd.Below(3)));
        return true;
    }
    std::vector<std::pair<const Cmd*, size_t>> slots;
    for (const Cmd& cmd : cmds) {
        const std::vector<std::string> toks = SplitFormat(cmd.format);
        for (size_t i = 0; i < toks.size(); ++i) {
            if (IsFreeText(toks[i])) {
                slots.emplace_back(&cmd, i);
            }
        }
    }
    if (slots.empty()) {
        return false;
    }
    const auto& [cmd, i] = rnd.Pick(slots);
    game.Say(pid, rnd.Chance(35), FillProbe(rnd, *cmd, i, rnd.Pick(k_probe_forms)));
    return true;
}

// ==================== 各种跑法 ====================

// 一局随机玩家的对局, 返回打没打完
static bool RunRandom(const Args& args, const uint64_t seed, const uint32_t match_seconds)
{
    Game game(args);
    if (!game.Start(args.users, args.players)) {
        return false;
    }
    struct Stat { uint32_t tries{0}, good{0}, idle{0}; };
    RandomPlayer rnd(seed);
    const auto match_deadline = std::min(deadline, Clock::now() + std::chrono::seconds(match_seconds));
    std::set<std::string> stages;
    std::map<std::string, Stat> stats;
    uint32_t stall = 0, steps = 0, timeouts = 0;
    const uint32_t leave_at = args.leave ? 3 + rnd.Below(60) : 0;
    while (!game.Done() && Clock::now() < match_deadline && timeouts <= 3000) {
        std::vector<uint32_t> alive;
        for (uint32_t p = 0; p < game.users(); ++p) {
            if (game.CanAct(p)) {
                alive.push_back(p);
            }
        }
        const auto wait = [&]
            {
                game.Timeout();
                stall = 0;
                ++timeouts;
            };
        if (alive.empty()) {
            wait();
            continue;
        }
        const std::vector<Cmd> cmds = ParseCommands(game.stage().CommandInfoC(true));
        std::string key;
        for (const Cmd& cmd : cmds) {
            key += cmd.desc + cmd.format + "\n";
        }
        if (stages.insert(key).second && stages.size() <= 60) {
            game.ShowHelp();
            if (args.probe) {
                ProbeStage(game, rnd, rnd.Pick(alive), cmds);
                continue;
            }
        }
        if (args.probe && rnd.Chance(30) && ProbeOnce(game, rnd, rnd.Pick(alive), cmds)) {
            continue;
        }
        if (++steps == leave_at && alive.size() > 1) {
            game.Leave(rnd.Pick(alive));
            continue;
        }
        if (cmds.empty() || stall > 30 + 12 * alive.size()) {
            wait();
            continue;
        }
        // 成功过的指令多发, 只查看信息、不推进的少发
        std::vector<double> weights;
        for (const Cmd& cmd : cmds) {
            const Stat& st = stats[cmd.desc + cmd.format];
            weights.push_back((1.0 + 6.0 * (st.good + 0.5) / (st.tries + 1)) * (st.idle > 4 && st.good == 0 ? 0.08 : 1.0));
        }
        double total = 0;
        for (const double w : weights) {
            total += w;
        }
        double r = total * rnd.Below(1000000) / 1000000.0;
        size_t i = 0;
        while (i + 1 < weights.size() && r >= weights[i]) {
            r -= weights[i++];
        }
        const std::string before = game.stage().StageInfoC();
        const StageErrCode rc = game.Say(rnd.Pick(alive), rnd.Chance(35), rnd.Command(cmds[i]));
        const bool good = rc == StageErrCode::READY || rc == StageErrCode::CHECKOUT || rc == StageErrCode::CONTINUE;
        const bool moved = !game.IsOver() && StripDigits(before) != StripDigits(game.stage().StageInfoC());
        Stat& st = stats[cmds[i].desc + cmds[i].format];
        ++st.tries;
        st.good += good || moved;
        st.idle += rc == StageErrCode::OK && !moved;
        stall = good || moved ? 0 : stall + 1;
    }
    game.Close();
    return game.IsOver();
}

static bool RunComputers(const Args& args)
{
    Game game(args);
    if (!game.Start(0, args.players)) {
        return false;
    }
    game.ShowHelp();
    // 开局后电脑会一直行动到终局, 停下来说明游戏在等超时
    for (uint32_t i = 0; i < 2000 && !game.Done() && !Expired(); ++i) {
        game.Timeout();
    }
    game.Close();
    return game.IsOver();
}

// 规则文字里「#规则 游戏名 …」「#新游戏 游戏名 …」这几条指令, 只留游戏名后面的参数
static std::vector<Cmd> MetaCommands(const std::string& meta)
{
    const std::string head = meta + " " + game_info.properties_->name_ + " ";
    std::vector<Cmd> out;
    for (Cmd cmd : ParseCommands(game_info.rule_)) {
        const size_t a = cmd.format.find(head), b = cmd.example.find(head);
        if (a <= 1 && b <= 1) { // 前面最多一个「#」
            cmd.format.erase(0, a + head.size());
            cmd.example.erase(0, b + head.size());
            out.push_back(std::move(cmd));
        }
    }
    return out;
}

// 能枚举的写法都列出来, 数字范围最多列 limit 个 (取两头); 示例本身排第一
static std::vector<std::string> Expand(const Cmd& cmd, const uint32_t limit)
{
    const std::vector<std::string> toks = SplitFormat(cmd.format), example = SplitWords(cmd.example);
    std::vector<std::string> out{cmd.example};
    if (!toks.empty() && toks.front().front() == '[') { // 「[配置1 配置2 …]」: 示例里的词再逐个单独试
        out.insert(out.end(), example.begin(), example.end());
    }
    const auto add = [&](const size_t at, const std::string& choice)
        {
            std::vector<std::string> words;
            for (size_t i = 0; i < toks.size(); ++i) {
                words.push_back(i == at ? choice : i < example.size() ? example[i] : "");
            }
            out.push_back(Join(words));
        };
    for (size_t i = 0; i < toks.size(); ++i) {
        const std::string body = Inside(toks[i], '[', ']').value_or(toks[i]);
        if (const auto inner = Inside(body, '<', '>')) {
            if (const auto range = ParseRange(*inner)) {
                const int64_t lo = static_cast<int64_t>(range->first), hi = static_cast<int64_t>(range->second);
                for (int64_t k = 0; k < limit && lo + k <= hi; ++k) {
                    add(i, std::to_string(k + 1 == limit ? hi : lo + k));
                }
            }
        } else if (body.find('|') != std::string::npos) {
            for (const std::string& choice : SplitChoices(body)) {
                add(i, choice);
            }
        }
    }
    std::set<std::string> seen;
    std::erase_if(out, [&](const std::string& s) { return s.empty() || !seen.insert(s).second; });
    return out;
}

// 收自由文本的参数依次换成探针, 其余照示例
static std::vector<std::string> ProbeLines(const std::vector<Cmd>& cmds)
{
    std::vector<std::string> out;
    for (const Cmd& cmd : cmds) {
        const std::vector<std::string> toks = SplitFormat(cmd.format), example = SplitWords(cmd.example);
        for (size_t i = 0; i < toks.size(); ++i) {
            for (const std::string& word : IsFreeText(toks[i]) ? k_probe_words : std::vector<std::string>{}) {
                std::vector<std::string> words;
                for (size_t k = 0; k < toks.size(); ++k) {
                    words.push_back(k == i ? word : k < example.size() ? example[k] : "");
                }
                out.push_back(Join(words));
            }
        }
    }
    return out;
}

// 接受自由文本的配置项, 每种探针一条。格式说明看不出来, 直接试
static std::vector<std::string> FreeTextOptions()
{
    std::vector<std::string> out;
    for (const Cmd& cmd : ParseCommands(NewOptions()->Info(true, false, ""))) {
        const std::vector<std::string> toks = SplitFormat(cmd.format);
        std::vector<std::string> values = k_probe_words;
        values.push_back(Join(k_probe_words)); // 能填好几个词的
        for (const std::string& value : values) {
            const std::string line = Join({toks.empty() ? "" : toks.front(), value});
            if (NewOptions()->SetOption(line.c_str())) {
                out.push_back(line);
            }
        }
    }
    return out;
}

static std::string OptionsHelp(const GameOptionsBase& options)
{
    return std::string("## 当前可使用的游戏命令\n\n### 查看信息\n1. 帮助\n\n ### 配置选项") + options.Info(true, true, "");
}

static void RunInfo()
{
    const OptionsPtr options = NewOptions();
    rec.Line(std::string("名称: ") + game_info.properties_->name_ + "\n开发者: " + game_info.properties_->developer_ + "\n简介: " + game_info.properties_->description_);
    rec.Line("人数上限: " + std::to_string(api.max_player(options.get())) + "  倍率: " + std::to_string(api.multiple(options.get())));
    rec.Message("简介", std::string(game_info.properties_->name_) + "\n" + game_info.properties_->developer_ + "\n" + game_info.properties_->description_);
    rec.Html("规则", game_info.rule_, 600);
    std::set<std::string> seen;
    for (const Cmd& cmd : MetaCommands("规则")) {
        for (const std::string& line : Expand(cmd, 150)) {
            rec.Command("规则 " + line);
            if (const char* const text = api.rule_command(line.c_str()); text && seen.insert(text).second) {
                rec.Message("规则指令 " + line, text);
            }
        }
    }
    rec.Html("配置", OptionsHelp(*options), 600);
    for (uint32_t i = 0; i < game_info.achievements_.size_; ++i) {
        rec.Message("成就", std::string(game_info.achievements_.data_[i].name_) + ": " + game_info.achievements_.data_[i].description_);
    }
    rec.Watch(k_watch_words);
    for (const std::string& line : ProbeLines(MetaCommands("规则"))) {
        rec.Command("规则 " + line);
        if (const char* const text = api.rule_command(line.c_str())) {
            rec.Message("规则指令", text);
        }
    }
    // 房主填的配置会显示在「帮助」和「#游戏信息」里
    const auto show = [](const GameOptionsBase& opts)
        {
            rec.Html("配置", OptionsHelp(opts), 600);
            std::string s;
            for (const char* const* p = opts.ShortInfo(); *p; ++p) {
                s += std::string(*p) + "\n";
            }
            rec.Message("游戏信息", s);
        };
    for (const std::string& line : ProbeLines(MetaCommands("新游戏"))) {
        const OptionsPtr opts = NewOptions();
        MutableGenericOptions generic = game_info.default_generic_options_;
        rec.Command("新游戏 " + line);
        if (api.init_command(line.c_str(), opts.get(), &generic) != INVALID_INIT_OPTIONS_COMMAND) {
            show(*opts);
        }
    }
    for (const std::string& line : FreeTextOptions()) {
        const OptionsPtr opts = NewOptions();
        rec.Command("配置 " + line);
        opts->SetOption(line.c_str());
        show(*opts);
    }
}

// 同一种配置开两局, 人数一个个试过去, 直到游戏接受
static void RunWith(const Args& args)
{
    uint32_t started = 0;
    for (const uint32_t users : {2, 3, 4, 1, 5, 6, 8}) {
        if (started >= 2 || Expired()) {
            return;
        }
        Args one = args;
        one.users = users;
        const uint64_t before = rec.messages();
        RunRandom(one, args.seed + users, 1);
        started += rec.messages() - before > 3;
    }
}

static void RunOptions(const Args& args)
{
    rec.Watch(k_watch_words);
    for (const std::string& line : FreeTextOptions()) {
        Args one = args;
        one.options.push_back(line);
        rec.Scene("配置 " + line);
        RunWith(one);
    }
}

static void RunVariants(const Args& args)
{
    std::vector<std::pair<std::string, Args>> jobs;
    for (const Cmd& cmd : MetaCommands("新游戏")) {
        for (const std::string& line : Expand(cmd, 2)) {
            jobs.emplace_back("预设 " + line, args).second.inits.push_back(line);
        }
    }
    for (const Cmd& cmd : ParseCommands(NewOptions()->Info(true, false, ""))) {
        for (const std::string& line : Expand(cmd, 2)) {
            jobs.emplace_back("配置 " + line, args).second.options.push_back(line);
        }
    }
    uint32_t tried = 0;
    for (const auto& [scene, one] : jobs) {
        if (Expired()) {
            break;
        }
        ++tried;
        rec.Scene(scene);
        RunWith(one);
    }
    rec.Event({"variants", std::to_string(tried), std::to_string(jobs.size())});
}

static bool RunMatches(const Args& args)
{
    if (args.probe) {
        rec.Watch(k_watch_words);
    }
    uint32_t over = 0;
    for (uint32_t i = 0; i < args.repeat && !Expired(); ++i) {
        over += args.mode == "computer" ? RunComputers(args) : RunRandom(args, args.seed + i, std::max<uint32_t>(3, args.seconds / args.repeat));
    }
    return over > 0;
}

static void OnCrash(const int sig)
{
    std::signal(sig, SIG_DFL);
    rec.Event({"problem", "crash", sig == SIGABRT ? "断言失败或没接住的异常" : sig == SIGSEGV ? "非法内存访问" : "信号 " + std::to_string(sig), rec.LastCommand()});
    rec.Finish();
    _exit(5);
}

} // namespace trial

int main(int argc, char** argv)
{
    using namespace trial;
    Args args;
    args.mode = argc > 1 ? argv[1] : "";
    const std::map<std::string, std::function<void(const std::string&)>> setters = {
        {"--so", [&](const std::string& v) { args.so = v; }},
        {"--out", [&](const std::string& v) { args.out = v; }},
        {"--res", [&](const std::string& v) { args.res = v; }},
        {"--avatar", [&](const std::string& v) { args.avatar = v; }},
        {"--init", [&](const std::string& v) { args.inits.push_back(v); }},
        {"--users", [&](const std::string& v) { args.users = std::stoul(v); }},
        {"--players", [&](const std::string& v) { args.players = std::stoul(v); }},
        {"--repeat", [&](const std::string& v) { args.repeat = std::stoul(v); }},
        {"--seconds", [&](const std::string& v) { args.seconds = std::stoul(v); }},
        {"--seed", [&](const std::string& v) { args.seed = std::stoull(v); }},
    };
    for (int i = 2; i < argc; ++i) {
        const std::string a = argv[i];
        if (a == "--probe" || a == "--leave") {
            (a == "--probe" ? args.probe : args.leave) = true;
        } else if (const auto it = setters.find(a); it != setters.end() && i + 1 < argc) {
            it->second(argv[++i]);
        } else {
            std::cerr << "不认识的参数 " << a << std::endl;
            return 2;
        }
    }
    if (args.out.empty()) {
        std::cerr << "缺少 --out" << std::endl;
        return 2;
    }
    rec.Open(args.out, args.avatar);
    enable_markdown_to_image = false; // 引擎的开关, 与游戏库共用一份: 游戏自己存的中间图不发给玩家, 不用真画
    for (const int sig : {SIGABRT, SIGSEGV, SIGFPE, SIGBUS, SIGILL}) {
        std::signal(sig, OnCrash);
    }
    if (!Load(args.so)) {
        return 3;
    }
    std::srand(static_cast<unsigned>(args.seed));
    deadline = Clock::now() + std::chrono::seconds(args.seconds);
    bool ok = true;
    if (args.mode == "info") {
        RunInfo();
    } else if (args.mode == "options") {
        RunOptions(args);
    } else if (args.mode == "variants") {
        RunVariants(args);
    } else {
        ok = RunMatches(args);
    }
    rec.Finish();
    return ok ? 0 : 1;
}
