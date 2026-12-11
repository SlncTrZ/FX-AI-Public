/* Renderer extracted from Anh Dinh's Muasaobang.html.
 * Original SHA256: aa927839936b750318ec2711246aa4030f4fa2deac0fa8cfa9fd1a1bfbd4211c
 * All original draw layers below are retained with configurable guards; this factory scopes
 * their original globals and adapts lifecycle/events outside the draw code.
 */
export function createMeteorEngine(onBoost = () => {}, starCount = 150) {
 function rayLength(x,y,angle) {
  return Math.min((width+150-x)/Math.cos(angle),(height+150-y)/Math.sin(angle));
 }
 function progress(meteor) {
  return Math.max(0,Math.min(1,Math.hypot(meteor.x-meteor.startX,meteor.y-meteor.startY)/meteor.totalJourney));
 }
 let width = 1, height = 1;
 let visualOptions = {glow:true,flare:true,glowIntensity:1.4,flareIntensity:1.6,tailWidth:3,tailLength:160};
 function recordBoostTelemetry(palette) { onBoost(palette.eventId); }
    const BOOST_PALETTES = [
      { name: 'Vàng Siêu Tân Tinh (Supernova)', rgb: '251, 191, 36', hex: '#fbbf24' },
      { name: 'Hồng Tinh Vân (Nebula Rose)',   rgb: '244, 63, 94',  hex: '#f43f5e' },
      { name: 'Xanh Ngọc Bích (Cosmic Jade)',   rgb: '16, 185, 129', hex: '#10b981' },
      { name: 'Tím Thạch Anh (Amethyst Void)', rgb: '168, 85, 247', hex: '#a855f7' },
      { name: 'Tia Sét Cyan (Electric Cyan)',  rgb: '56, 189, 248', hex: '#38bdf8' },
      { name: 'Băng Lam Bắc Cực (Arctic Azure)', rgb: '96, 165, 250', hex: '#60a5fa' }
    ];

    // 1. SAO TĨNH NỀN TRỜI
    const bgStars = Array.from({ length: starCount }, () => ({
      x: Math.random() * width,
      y: Math.random() * height,
      r: Math.random() * 0.9 + 0.2,
      alpha: Math.random() * 0.5 + 0.2,
      twinkle: Math.random() * 0.02 + 0.005
    }));

    // 2. MẢNH VỤN TÀN TÍCH BẮN RA TỪ SIÊU TÂN TINH
    class SupernovaEjecta {
      constructor(x, y, angle, color) {
        this.x = x;
        this.y = y;
        this.color = color;

        const ejectaAngle = Math.random() * Math.PI * 2;
        const blastSpeed = Math.random() * 12 + 6;

        const vx0 = Math.cos(ejectaAngle) * blastSpeed;
        const vy0 = Math.sin(ejectaAngle) * blastSpeed * 0.5;

        const shockAngle = angle + Math.PI / 2;
        this.vx = vx0 * Math.cos(shockAngle) - vy0 * Math.sin(shockAngle);
        this.vy = vx0 * Math.sin(shockAngle) + vy0 * Math.cos(shockAngle);

        this.size = Math.random() * 2.2 + 0.8;
        this.life = Math.random() * 35 + 25;
        this.maxLife = this.life;
      }
      update() {
        this.x += this.vx;
        this.y += this.vy;
        this.vx *= 0.96;
        this.vy *= 0.96;
        this.life--;
      }
      draw(c) {
        const a = Math.max(0, this.life / this.maxLife);
        c.fillStyle = `rgba(${this.color}, ${a * 0.85})`;
        c.beginPath();
        c.arc(this.x, this.y, this.size * (0.5 + a * 0.5), 0, Math.PI * 2);
        c.fill();
      }
    }

    // 3. SÓNG XUNG KÍCH SIÊU TÂN TINH XOAY 90 ĐỘ
    let shockwaves = [];
    class SupernovaShockwave {
      constructor(startX, startY, angle, meteorSpeed, color) {
        this.x = startX;
        this.y = startY;
        this.angle = angle;
        this.color = color;

        this.driftSpeed = meteorSpeed * 0.78;
        this.radius = 10;
        this.maxRadius = Math.max(width, height) * 0.54;
        this.expansionSpeed = 26;
        this.alpha = 1.0;

        this.ejectaParticles = Array.from({ length: 42 }, () => new SupernovaEjecta(this.x, this.y, this.angle, this.color));
      }

      update() {
        this.x += Math.cos(this.angle) * this.driftSpeed;
        this.y += Math.sin(this.angle) * this.driftSpeed;
        this.driftSpeed *= 0.95;

        this.radius += this.expansionSpeed;
        this.expansionSpeed = Math.max(2.2, this.expansionSpeed * 0.962);

        const progress = this.radius / this.maxRadius;
        this.alpha = Math.max(0, Math.pow(Math.max(0,1 - progress), 1.4));

        for (let i = this.ejectaParticles.length - 1; i >= 0; i--) {
          this.ejectaParticles[i].update();
          if (this.ejectaParticles[i].life <= 0) this.ejectaParticles.splice(i, 1);
        }
      }

      draw(c) {
        if (this.alpha <= 0.01) return;

        for (const p of this.ejectaParticles) {
          p.draw(c);
        }

        c.save();
        c.translate(this.x, this.y);
        c.rotate(this.angle + Math.PI / 2);
        c.scale(2.0, 1.05);

        // Mây khí plasma
        const nebularRadius = this.radius * 1.04;
        const nebularGrad = c.createRadialGradient(0, 0, this.radius * 0.72, 0, 0, nebularRadius);
        nebularGrad.addColorStop(0, 'rgba(255, 255, 255, 0)');
        nebularGrad.addColorStop(0.5, `rgba(${this.color}, ${0.28 * this.alpha})`);
        nebularGrad.addColorStop(0.9, `rgba(${this.color}, ${0.12 * this.alpha})`);
        nebularGrad.addColorStop(1, 'rgba(0, 0, 0, 0)');

        c.fillStyle = nebularGrad;
        c.beginPath();
        c.arc(0, 0, nebularRadius, 0, Math.PI * 2);
        c.fill();

        // Vành ngoài
        c.strokeStyle = `rgba(255, 255, 255, ${0.9 * this.alpha})`;
        c.lineWidth = Math.max(1.2, 4.0 * this.alpha);
        c.beginPath();
        c.arc(0, 0, this.radius, 0, Math.PI * 2);
        c.stroke();

        // Vành phản xạ
        if (this.radius > 30) {
          const innerR = this.radius * 0.86;
          c.strokeStyle = `rgba(${this.color}, ${0.65 * this.alpha})`;
          c.lineWidth = Math.max(0.8, 2.2 * this.alpha);
          c.beginPath();
          c.arc(0, 0, innerR, 0, Math.PI * 2);
          c.stroke();
        }

        // Lõi sóng
        if (this.radius > 60 && this.alpha > 0.15) {
          const coreEchoR = this.radius * 0.68;
          c.strokeStyle = `rgba(${this.color}, ${0.35 * this.alpha})`;
          c.lineWidth = 1.2 * this.alpha;
          c.beginPath();
          c.arc(0, 0, coreEchoR, 0, Math.PI * 2);
          c.stroke();
        }

        c.restore();
      }
    }

    // 4. TÀN LỬA RƠI THEO MÀU BOOST
    let boostSparks = [];
    class Spark {
      constructor(x, y, color) {
        this.x = x;
        this.y = y;
        this.color = color;
        this.size = Math.random() * 1.8 + 0.6;
        this.vx = (Math.random() - 0.5) * 1.2;
        this.vy = (Math.random() - 0.5) * 1.2;
        this.life = Math.random() * 18 + 12;
        this.maxLife = this.life;
      }
      update() {
        this.x += this.vx;
        this.y += this.vy;
        this.life--;
      }
      draw(c) {
        const a = Math.max(0, this.life / this.maxLife);
        c.fillStyle = `rgba(${this.color}, ${a * 0.75})`;
        c.beginPath();
        c.arc(this.x, this.y, this.size, 0, Math.PI * 2);
        c.fill();
      }
    }

    // 5. LỚP SAO BĂNG THƯỜNG
    class SkyMeteor {
      constructor(spreadRandomly = false) {
        this.init(spreadRandomly);
      }

      init(spreadRandomly = false) {
        this.angle = (Math.PI / 4.4) + (Math.random() - 0.5) * 0.08;
        const depth = Math.random();

        this.speed = depth * 3.8 + 3.2;
        this.length = depth * 100 + 50;
        this.headSize = depth * 0.9 + 1.3;
        this.opacity = depth * 0.45 + 0.4;

        const colors = ['56, 189, 248', '125, 211, 252', '224, 242, 254', '168, 85, 247', '253, 230, 138'];
        this.color = colors[Math.floor(Math.random() * colors.length)];

        if (spreadRandomly) {
          this.x = Math.random() * (width + 300) - 150;
          this.y = Math.random() * (height + 300) - 150;
        } else {
          if (Math.random() > 0.4) {
            this.x = Math.random() * (width + 200) - 150;
            this.y = -60;
          } else {
            this.x = -80;
            this.y = Math.random() * (height * 0.7);
          }
        }
        this.startX=this.x;this.startY=this.y;
        this.totalJourney=rayLength(this.startX,this.startY,this.angle);
      }

      update() {
        this.x += Math.cos(this.angle) * this.speed;
        this.y += Math.sin(this.angle) * this.speed;
        if (this.x > width + 150 || this.y > height + 150) {
          this.init(false);
        }
      }

      draw(context) {
        const dx = Math.cos(this.angle);
        const dy = Math.sin(this.angle);
        const tailX = this.x - dx * this.length;
        const tailY = this.y - dy * this.length;

        if(visualOptions.glow){
        context.save();context.globalAlpha *= Math.min(1,visualOptions.glowIntensity/1.4);
        const outerGlow = context.createLinearGradient(this.x, this.y, tailX, tailY);
        outerGlow.addColorStop(0, `rgba(${this.color}, ${this.opacity * 0.45})`);
        outerGlow.addColorStop(0.35, `rgba(${this.color}, ${this.opacity * 0.12})`);
        outerGlow.addColorStop(1, 'rgba(0, 0, 0, 0)');

        context.strokeStyle = outerGlow;
        context.lineWidth = this.headSize * 2.8;
        context.lineCap = 'round';
        context.beginPath();
        context.moveTo(this.x, this.y);
        context.lineTo(tailX, tailY);
        context.stroke();

        context.restore();}

        const coreGrad = context.createLinearGradient(this.x, this.y, tailX, tailY);
        coreGrad.addColorStop(0, `rgba(255, 255, 255, ${this.opacity})`);
        coreGrad.addColorStop(0.25, `rgba(${this.color}, ${this.opacity * 0.8})`);
        coreGrad.addColorStop(1, 'rgba(255, 255, 255, 0)');

        context.strokeStyle = coreGrad;
        context.lineWidth = this.headSize * 0.85 * visualOptions.tailWidth / 3;
        context.beginPath();
        context.moveTo(this.x, this.y);
        context.lineTo(tailX, tailY);
        context.stroke();

        if(visualOptions.glow){
        context.save();context.globalAlpha *= Math.min(1,visualOptions.glowIntensity/1.4);
        const glowRadius = this.headSize * 3.2;
        const halo = context.createRadialGradient(this.x, this.y, 0, this.x, this.y, glowRadius);
        halo.addColorStop(0, `rgba(${this.color}, ${this.opacity * 0.6})`);
        halo.addColorStop(0.45, `rgba(${this.color}, ${this.opacity * 0.12})`);
        halo.addColorStop(1, 'rgba(0, 0, 0, 0)');

        context.fillStyle = halo;
        context.beginPath();
        context.arc(this.x, this.y, glowRadius, 0, Math.PI * 2);
        context.fill();

        context.restore();}

        context.fillStyle = `rgba(255, 255, 255, ${this.opacity})`;
        context.beginPath();
        context.arc(this.x, this.y, this.headSize * 0.65, 0, Math.PI * 2);
        context.fill();
      }
    }

    // 6. SAO BĂNG ĐẶC BIỆT: BOOST SỚM + FLARE MẠNH HƠN 50%
    class BoostMeteor {
      constructor(palette) {
        this.angle = Math.PI / 4.2;
        this.palette = palette;

        this.startX = Math.random() * (width * 0.25) - 80;
        this.startY = -80;
        this.x = this.startX;
        this.y = this.startY;

        this.totalJourney = rayLength(this.startX,this.startY,this.angle);
        this.distanceTraveled = 0;

        // Vị trí Boost tại 22% hành trình
        this.boostThreshold = this.totalJourney * .15;

        this.baseSpeed = 4.0;
        this.speed = this.baseSpeed;
        this.length = 80;
        this.headSize = 1.6;
        this.alive = true;

        this.hasBoosted = false;
        this.boostFactor = 0;
      }

      triggerSupernova() {
        if (this.hasBoosted) return;
        this.hasBoosted = true;
        this.boostFactor = 0.25;

        shockwaves.push(new SupernovaShockwave(
          this.x, 
          this.y, 
          this.angle, 
          this.speed, 
          this.palette.rgb
        ));

        recordBoostTelemetry(this.palette);
      }

      update() {
        this.x += Math.cos(this.angle) * this.speed;
        this.y += Math.sin(this.angle) * this.speed;
        this.distanceTraveled += this.speed;

        if (!this.hasBoosted && this.distanceTraveled >= this.boostThreshold) {
          this.triggerSupernova();
        }

        if (this.hasBoosted) {
          if (this.boostFactor < 1) {
            this.boostFactor = Math.min(1, this.boostFactor + 0.05);
          }
          this.speed = this.baseSpeed + this.boostFactor * 2.8;
          this.headSize = 1.6 + this.boostFactor * 2.9;
          this.length = 80 + this.boostFactor * 240;

          if (Math.random() > 0.3) {
            boostSparks.push(new Spark(this.x, this.y, this.palette.rgb));
          }
        }

        if (this.x > width + 300 || this.y > height + 300) {
          this.alive = false;
        }
      }

      draw(context) {
        const dx = Math.cos(this.angle);
        const dy = Math.sin(this.angle);
        const tailX = this.x - dx * this.length;
        const tailY = this.y - dy * this.length;

        // Vệt đuôi
        if(visualOptions.glow){
        context.save();context.globalAlpha *= Math.min(1,visualOptions.glowIntensity/1.4);
        const outerGlow = context.createLinearGradient(this.x, this.y, tailX, tailY);
        const outerAlpha = 0.5 + this.boostFactor * 0.45;
        outerGlow.addColorStop(0, `rgba(${this.palette.rgb}, ${outerAlpha})`);
        outerGlow.addColorStop(0.35, `rgba(${this.palette.rgb}, ${0.15 + this.boostFactor * 0.25})`);
        outerGlow.addColorStop(1, 'rgba(0, 0, 0, 0)');

        context.strokeStyle = outerGlow;
        context.lineWidth = this.headSize * (2.8 + this.boostFactor * 1.6);
        context.lineCap = 'round';
        context.beginPath();
        context.moveTo(this.x, this.y);
        context.lineTo(tailX, tailY);
        context.stroke();

        context.restore();}

        const coreGrad = context.createLinearGradient(this.x, this.y, tailX, tailY);
        coreGrad.addColorStop(0, '#ffffff');
        coreGrad.addColorStop(0.25, `rgba(${this.palette.rgb}, 0.9)`);
        coreGrad.addColorStop(1, 'rgba(255, 255, 255, 0)');

        context.strokeStyle = coreGrad;
        context.lineWidth = this.headSize * 0.95 * visualOptions.tailWidth / 3;
        context.beginPath();
        context.moveTo(this.x, this.y);
        context.lineTo(tailX, tailY);
        context.stroke();

        // Hào quang kép elip
        if (visualOptions.glow && this.boostFactor > 0.05) {
          context.save();
          context.translate(this.x, this.y);
          context.rotate(this.angle);

          context.scale(2.2, 1.0);
          const outerRadius = 25 + this.boostFactor * 28;
          const outerEllipseHalo = context.createRadialGradient(0, 0, 0, 0, 0, outerRadius);
          outerEllipseHalo.addColorStop(0, `rgba(${this.palette.rgb}, ${0.52 * this.boostFactor})`);
          outerEllipseHalo.addColorStop(0.4, `rgba(${this.palette.rgb}, ${0.18 * this.boostFactor})`);
          outerEllipseHalo.addColorStop(1, 'rgba(0, 0, 0, 0)');

          context.fillStyle = outerEllipseHalo;
          context.beginPath();
          context.arc(0, 0, outerRadius, 0, Math.PI * 2);
          context.fill();

          const innerRadius = 11 + this.boostFactor * 13;
          const innerEllipseHalo = context.createRadialGradient(0, 0, 0, 0, 0, innerRadius);
          innerEllipseHalo.addColorStop(0, '#ffffff');
          innerEllipseHalo.addColorStop(0.35, `rgba(${this.palette.rgb}, ${0.85 * this.boostFactor})`);
          innerEllipseHalo.addColorStop(1, 'rgba(0, 0, 0, 0)');

          context.fillStyle = innerEllipseHalo;
          context.beginPath();
          context.arc(0, 0, innerRadius, 0, Math.PI * 2);
          context.fill();

          context.restore();
        } else if(visualOptions.glow) {
          const glowRadius = this.headSize * 3.2;
          const halo = context.createRadialGradient(this.x, this.y, 0, this.x, this.y, glowRadius);
          halo.addColorStop(0, `rgba(${this.palette.rgb}, 0.6)`);
          halo.addColorStop(0.5, 'rgba(0, 0, 0, 0)');
          context.fillStyle = halo;
          context.beginPath();
          context.arc(this.x, this.y, glowRadius, 0, Math.PI * 2);
          context.fill();
        }

        context.fillStyle = '#ffffff';
        context.beginPath();
        context.arc(this.x, this.y, this.headSize * 0.85, 0, Math.PI * 2);
        context.fill();

        // -------------------------------------------------------------
        // HIỆU ỨNG FLARE QUANG HỌC TĂNG CƯỜNG THÊM 50%
        // -------------------------------------------------------------
        if (visualOptions.flare && this.boostFactor > 0.15) {
          context.save();
          context.globalAlpha *= Math.min(1,visualOptions.flareIntensity/1.6);
          context.translate(this.x, this.y);

          // 1. ANAMORPHIC STREAK TĂNG 50%: Dài 66px (trước là 44px), Dày 2.4px (trước là 1.6px)
          const streakLen = 66 * this.boostFactor;
          const streakGrad = context.createLinearGradient(-streakLen, 0, streakLen, 0);
          streakGrad.addColorStop(0, 'rgba(255, 255, 255, 0)');
          streakGrad.addColorStop(0.3, `rgba(${this.palette.rgb}, ${0.6 * this.boostFactor})`);
          streakGrad.addColorStop(0.5, `rgba(255, 255, 255, ${0.98 * this.boostFactor})`);
          streakGrad.addColorStop(0.7, `rgba(${this.palette.rgb}, ${0.6 * this.boostFactor})`);
          streakGrad.addColorStop(1, 'rgba(255, 255, 255, 0)');

          context.strokeStyle = streakGrad;
          context.lineWidth = 2.4;
          context.beginPath();
          context.moveTo(-streakLen, 0);
          context.lineTo(streakLen, 0);
          context.stroke();

          // 2. DIAMOND STARBURST TĂNG 50%: Dài 36px (trước là 24px), Rộng 3.8px (trước là 2.5px)
          context.rotate(this.angle);
          const flareLen = 36 * this.boostFactor;
          const flareWidth = 3.8 * this.boostFactor;

          // A. Lớp quầng màu phát sáng mờ bao quanh tia kim cương
          context.fillStyle = `rgba(${this.palette.rgb}, ${0.45 * this.boostFactor})`;
          context.beginPath();
          context.moveTo(-flareLen * 1.08, 0);
          context.lineTo(0, -flareWidth * 1.35);
          context.lineTo(flareLen * 1.08, 0);
          context.lineTo(0, flareWidth * 1.35);
          context.closePath();
          context.fill();

          // B. Cánh tia ngang kim cương chính (Lõi trắng sáng rực)
          context.fillStyle = `rgba(255, 255, 255, ${0.95 * this.boostFactor})`;
          context.beginPath();
          context.moveTo(-flareLen, 0);
          context.lineTo(0, -flareWidth);
          context.lineTo(flareLen, 0);
          context.lineTo(0, flareWidth);
          context.closePath();
          context.fill();

          // C. Cánh tia dọc vuông góc
          const verticalLen = flareLen * 0.65; // ~23.4px
          context.beginPath();
          context.moveTo(0, -verticalLen);
          context.lineTo(-flareWidth * 0.8, 0);
          context.lineTo(0, verticalLen);
          context.lineTo(flareWidth * 0.8, 0);
          context.closePath();
          context.fill();

          // D. Chấm tâm lấp lánh (Hotspot Glint)
          context.fillStyle = '#ffffff';
          context.beginPath();
          context.arc(0, 0, 3.2 * this.boostFactor, 0, Math.PI * 2);
          context.fill();

          context.restore();
        }
      }
    }



 return {
  palettes: BOOST_PALETTES,
  configure(options) { visualOptions = {...visualOptions, ...options}; },
  setStarCount(count) {
   bgStars.length = Math.min(bgStars.length,count);
   while(bgStars.length < count)bgStars.push({x:Math.random()*width,y:Math.random()*height,r:Math.random()*.9+.2,alpha:Math.random()*.5+.2,twinkle:Math.random()*.02+.005});
  },
  drawMeteor(meteor,ctx) {
   const length = meteor.length;
   meteor.length *= visualOptions.tailLength/160;
   meteor.draw(ctx);
   meteor.length = length;
  },
  resize(w, h) {
   for (const star of bgStars) {star.x = star.x / width * w; star.y = star.y / height * h;}
   width = w; height = h;
  },
  createSky(spread = false) { return new SkyMeteor(spread); },
  resetEarly(meteor) {
   meteor.init(false);meteor.x=Math.random()*width*.25;meteor.y=0;
   meteor.startX=meteor.x;meteor.startY=meteor.y;meteor.totalJourney=rayLength(meteor.x,meteor.y,meteor.angle);
  },
  journeyProgress(meteor) { return progress(meteor); },
  createBoost(index, eventId, start, threshold = .15, igniteImmediate = false) {
   const meteor = new BoostMeteor({...BOOST_PALETTES[index], eventId});
   meteor.x=start.x;meteor.y=start.y;meteor.angle=start.angle;
   meteor.startX=start.startX;meteor.startY=start.startY;meteor.totalJourney=start.totalJourney;
   meteor.boostThreshold=meteor.totalJourney*threshold;
   meteor.distanceTraveled=Math.hypot(start.x-start.startX,start.y-start.startY);
   if (igniteImmediate) {
     meteor.triggerSupernova();
   }
   return meteor;
  },
  effectAlpha(id) { return Math.max(0,...shockwaves.filter(w=>w.eventId===id).map(w=>w.alpha)); },
  updateBoost(meteor, eventId) {
   const waves = shockwaves.length, sparks = boostSparks.length;
   meteor.update();
   for (let i = waves; i < shockwaves.length; i++) shockwaves[i].eventId = eventId;
   for (let i = sparks; i < boostSparks.length; i++) boostSparks[i].eventId = eventId;
  },
  tickEffects() {
   for (const wave of shockwaves) wave.update();
   for (const spark of boostSparks) spark.update();
   shockwaves = shockwaves.filter(wave => wave.alpha > 0.01);
   boostSparks = boostSparks.filter(spark => spark.life > 0);
  },
  drawBackground(ctx, animate = true) {
   for (const star of bgStars) {
    if(animate)star.alpha += star.twinkle;
    ctx.fillStyle = `rgba(255,255,255,${Math.abs(Math.sin(star.alpha)) * 0.4})`;
    ctx.beginPath(); ctx.arc(star.x, star.y, star.r, 0, Math.PI * 2); ctx.fill();
   }
  },
  drawEffects(ctx) { for (const wave of shockwaves) wave.draw(ctx); for (const spark of boostSparks) spark.draw(ctx); },
  removeEffects(id) {
   shockwaves = shockwaves.filter(wave => wave.eventId !== id);
   boostSparks = boostSparks.filter(spark => spark.eventId !== id);
  },
  get effectCount() { return shockwaves.length + boostSparks.length; },
 };
}
